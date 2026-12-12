"""String exception messages survive native error propagation and cleanup."""
import subprocess
import sys

import pytest

from pyfasm import PyFasmCompiler


def assert_failure(tmp_path, definitions, body, kind, message, python_message=None):
    entry = tmp_path / 'main.py'
    entry.write_text(definitions + '\ndef main():\n' + body +
                     "\nif __name__ == '__main__':\n    main()\n", encoding='utf-8')
    expected = subprocess.run([sys.executable, str(entry)], capture_output=True,
                              encoding='utf-8', timeout=10)
    ok, binary, log = PyFasmCompiler().compile_file(str(entry), strict=True)
    assert ok, log
    actual = subprocess.run([binary], capture_output=True, encoding='utf-8', timeout=10)
    assert expected.returncode == actual.returncode == 1
    assert actual.stdout == expected.stdout
    suffix = kind + (': ' + message if message else '')
    python_suffix = kind + (': ' + python_message if python_message is not None
                            else ': ' + message if message else '')
    assert expected.stderr.rstrip().endswith(python_suffix), expected.stderr
    assert actual.stderr == 'PyFASM native runtime error: ' + suffix + '\n'


@pytest.mark.parametrize('kind', ['ValueError', 'TypeError', 'RuntimeError', 'Exception',
                                  'AssertionError', 'OSError'])
def test_builtin_string_messages(tmp_path, kind):
    assert_failure(tmp_path, '', f'    raise {kind}("explicit message")\n', kind, 'explicit message')


def test_key_error_diagnostic_uses_exception_text(tmp_path):
    assert_failure(tmp_path, '', '    raise KeyError("missing")\n',
                   'KeyError', "'missing'")


@pytest.mark.parametrize('message', ['', 'Ошибка: café — 日本語', 'first\nsecond'])
def test_dynamic_string_message_evaluates_once_before_unwind(tmp_path, message):
    assert_failure(tmp_path, f'''
def message() -> str:
    print("message evaluated")
    return {message!r}
def fail(depth: int):
    if depth:
        try:
            fail(depth - 1)
        finally:
            print(depth)
    else:
        raise ValueError(message())
''', '    fail(3)\n', 'ValueError', message)


@pytest.mark.parametrize('reraised', [False, True])
def test_pending_message_survives_nested_handled_error_and_reraise(tmp_path, reraised):
    definitions = '''
def noise():
    try:
        raise TypeError("different handled message")
    except TypeError:
        print("noise handled")
def fail():
    try:
        raise ValueError("original message")
'''
    if reraised:
        definitions += '''
    except ValueError:
        noise()
        raise
'''
    else:
        definitions += '''
    finally:
        noise()
'''
    assert_failure(tmp_path, definitions, '    fail()\n', 'ValueError', 'original message')


def test_context_exit_and_generator_keep_pending_message(tmp_path):
    assert_failure(tmp_path, '''
class Guard:
    def __enter__(self) -> int:
        return 1
    def __exit__(self, a, b, c) -> bool:
        print("exit")
        return False
def broken():
    yield 1
    raise ValueError("generator message")
def consume():
    with Guard():
        try:
            print(list(broken()))
        finally:
            print("finally")
''', '    consume()\n', 'ValueError', 'generator message')


def test_replacement_error_replaces_message(tmp_path):
    assert_failure(tmp_path, '''
def fail():
    try:
        raise ValueError("old message")
    finally:
        raise TypeError("replacement")
''', '    fail()\n', 'TypeError', 'replacement')


def test_payload_free_error_does_not_inherit_message(tmp_path):
    assert_failure(tmp_path, '', '''
    try:
        raise ValueError("must not leak")
    except ValueError:
        print("handled")
    raise TypeError
''', 'TypeError', '')


def test_assert_string_message(tmp_path):
    assert_failure(tmp_path, '''
def message() -> str:
    print("assert message evaluated")
    return "assert detail"
''', '    assert True, message()\n    assert False, message()\n',
                   'AssertionError', 'assert detail')


def test_error_evaluating_message_replaces_requested_error(tmp_path):
    assert_failure(tmp_path, '''
def message() -> str:
    print("evaluating")
    raise TypeError("message evaluation failed")
''', '    raise ValueError(message())\n', 'TypeError', 'message evaluation failed')


def test_implicit_error_resets_old_message(tmp_path):
    with pytest.raises(ZeroDivisionError) as error:
        1 // 0
    assert_failure(tmp_path, '', '''
    try:
        raise ValueError("old explicit message")
    except ValueError:
        print("handled")
    zero = 0
    print(1 // zero)
''', 'ZeroDivisionError', str(error.value))


def test_generator_stop_iteration_replaces_message_for_pep479(tmp_path):
    assert_failure(tmp_path, '''
def broken():
    yield 1
    raise StopIteration("original stop message")
''', '    print(list(broken()))\n', 'RuntimeError', 'generator raised StopIteration')


def test_message_crosses_imported_function(tmp_path):
    (tmp_path / 'library.py').write_text('def fail():\n    raise ValueError("imported message")\n',
                                       encoding='utf-8')
    assert_failure(tmp_path, 'from library import fail\n', '    fail()\n',
                   'ValueError', 'imported message')


@pytest.mark.parametrize('expression', [
    'ValueError(1.5)', 'ValueError([1])', 'ValueError(message="a")',
])
@pytest.mark.parametrize('strict', [False, True])
def test_general_exception_args_remain_explicitly_unsupported(tmp_path, expression, strict):
    entry = tmp_path / 'main.py'
    entry.write_text(f'def main():\n    raise {expression}\n', encoding='utf-8')
    ok, report = PyFasmCompiler().check_file(str(entry), strict=strict)
    assert not ok
    assert any(d.code == 'E3005' and d.lineno == 2 for d in report.errors)
