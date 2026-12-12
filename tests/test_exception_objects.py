"""Stable native exception references and lexical except-target cleanup."""
import subprocess

import pytest

from pyfasm import PyFasmCompiler
from test_native_exception_propagation import assert_matches


@pytest.mark.parametrize('kind', ['ValueError', 'TypeError', 'KeyError', 'Exception'])
@pytest.mark.parametrize('args', ['', '"detail"', '""'])
def test_binding_args_text_repr_and_identity(tmp_path, kind, args):
    assert_matches(tmp_path, '', f'''
    original = {kind}({args})
    try:
        raise original
    except Exception as error:
        saved = error
        print(error is original)
        print(error.args)
        print(len(error.args))
        print(str(error))
        print(repr(error))
        print(error)
        print(isinstance(error, {kind}))
        print(isinstance(error, BaseException))
        print(isinstance(error, (RuntimeError, {kind})))
    print(str(saved))
    try:
        print(error)
    except UnboundLocalError:
        print("target deleted")
    return 0
''')


def test_reraise_keeps_identity_through_calls_and_finally(tmp_path):
    assert_matches(tmp_path, '''
def noise():
    try:
        raise TypeError("noise")
    except TypeError as other:
        print(str(other))
def relay():
    try:
        raise ValueError("original")
    except ValueError as error:
        saved = error
        noise()
        try:
            raise
        except ValueError as again:
            print(again is saved)
            print(again.args)
        raise saved
    finally:
        print("relay cleanup")
''', '''
    try:
        relay()
    except ValueError as caught:
        print(str(caught))
    return 0
''')


def test_target_cleanup_on_loop_transfers_and_error(tmp_path):
    assert_matches(tmp_path, '', '''
    for index in range(3):
        try:
            raise ValueError("loop")
        except ValueError as error:
            print(error.args)
            if index == 0:
                continue
            break
    try:
        print(error)
    except UnboundLocalError:
        print("deleted after loop")
    try:
        try:
            raise ValueError("first")
        except ValueError as error:
            raise TypeError("second")
    except TypeError as other:
        print(str(other))
        try:
            print(error)
        except UnboundLocalError:
            print("deleted on error")
    return 0
''')


def test_return_alias_survives_target_deletion(tmp_path):
    assert_matches(tmp_path, '''
def read() -> str:
    try:
        raise ValueError("return value")
    except ValueError as error:
        try:
            return str(error)
        finally:
            print(error.args)
    finally:
        try:
            print(error)
        except UnboundLocalError:
            print("deleted before outer finally")
''', '''
    print(read())
    return 0
''')


def test_typed_return_parameter_and_args_alias(tmp_path):
    assert_matches(tmp_path, '''
def caught() -> Exception:
    try:
        raise ValueError("escaped reference")
    except ValueError as error:
        return error
def show(value: Exception):
    print(str(value))
    print(value.args)
''', '''
    saved = caught()
    show(saved)
    arguments = saved.args
    print(arguments)
    print(arguments[0])
    print(arguments[-1])
    for index in [-2, 1, 100]:
        try:
            print(arguments[index])
        except IndexError as problem:
            print(str(problem))
    empty = ValueError()
    try:
        print(empty.args[0])
    except IndexError as problem:
        print(str(problem))
    return 0
''')


def test_nested_handlers_using_same_target_name(tmp_path):
    assert_matches(tmp_path, '', '''
    try:
        raise ValueError("outer")
    except ValueError as error:
        saved = error
        try:
            raise TypeError("inner")
        except TypeError as error:
            print(str(error))
        try:
            print(error)
        except UnboundLocalError:
            print("inner deleted shared name")
        try:
            raise
        except ValueError as again:
            print(again is saved)
    return 0
''')


@pytest.mark.parametrize('message', ["can't", '"quotes" and \'quotes\'', 'a\\b\tc\nd\r', '\x01\x7f', 'Ошибка café 日本語'])
def test_exception_repr_and_args_escape_strings(tmp_path, message):
    assert_matches(tmp_path, '', f'''
    try:
        raise KeyError({message!r})
    except KeyError as error:
        print(repr(error))
        print(error.args)
        print(str(error))
    return 0
''')


@pytest.mark.parametrize('operation', [
    'error.args = ("changed",)', 'error.args[0] = "changed"',
    'error.__traceback__', 'error.with_traceback(None)',
    'error = 12', 'saved = error\n        saved = 12',
    'values = [error]',
    'print(type(error))', 'print(error + 1)', 'print(error < error)',
    'print(-error)', 'print(error.args[:])', 'del error.args[0]',
    'print((error := 12))', 'for error in range(2):\n            print(error)',
])
@pytest.mark.parametrize('strict', [False, True])
def test_unsupported_exception_operations_are_diagnosed(tmp_path, operation, strict):
    entry = tmp_path / 'main.py'
    entry.write_text('def main():\n    try:\n        raise ValueError("original")\n'
                     '    except ValueError as error:\n        ' + operation + '\n', encoding='utf-8')
    ok, report = PyFasmCompiler().check_file(str(entry), strict=strict)
    assert not ok
    assert any(d.code == 'E3005' and d.file_path == str(entry) for d in report.errors)


def test_closure_captured_target_is_diagnosed(tmp_path):
    entry = tmp_path / 'main.py'
    entry.write_text('''
def main():
    try:
        raise ValueError("captured")
    except ValueError as error:
        def capture():
            return error
        print(capture())
''', encoding='utf-8')
    ok, report = PyFasmCompiler().check_file(str(entry))
    assert not ok
    assert any(d.code == 'E3005' for d in report.errors)


def test_binding_file_error_exposes_object(tmp_path):
    entry = tmp_path / 'main.py'
    missing = tmp_path / 'missing' / 'file.txt'
    entry.write_text(f'''
def main():
    try:
        open({str(missing)!r})
    except FileNotFoundError as error:
        print(error.args)
        print(error.filename)
    return 0
if __name__ == '__main__':
    main()
''', encoding='utf-8')
    ok, binary, log = PyFasmCompiler().compile_file(str(entry), strict=True)
    assert ok, log
    result = subprocess.run([binary], capture_output=True, text=True, timeout=10)
    assert result.returncode == 0
    assert result.stdout == f"(2, 'No such file or directory')\n{missing}\n"
    assert result.stderr == ''


def test_assert_binding_and_deleted_alias(tmp_path):
    assert_matches(tmp_path, '', '''
    try:
        assert False, "assert args"
    except AssertionError as error:
        saved = error
        print(error.args)
    print(str(saved))
    del saved
    try:
        print(saved)
    except UnboundLocalError:
        print("deleted alias")
    try:
        assert False
    except AssertionError as error:
        print(error.args)
    return 0
''')


def test_object_identity_crosses_context_and_generator_cleanup(tmp_path):
    assert_matches(tmp_path, '''
class Guard:
    def __enter__(self) -> int:
        return 1
    def __exit__(self, a, b, c) -> bool:
        print("exit")
        return False
def relay(value: Exception):
    with Guard():
        try:
            raise value
        finally:
            print("relay finally")
def broken(value: Exception):
    yield 1
    relay(value)
    yield 2
def stopped():
    yield 1
    raise StopIteration("stop payload")
''', '''
    original = ValueError("original reference")
    try:
        print(list(broken(original)))
    except ValueError as error:
        print(error is original)
        print(error.args)
    try:
        print(list(stopped()))
    except RuntimeError as error:
        print(str(error))
        print(error.args)
    return 0
''')
