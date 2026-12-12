"""Scalar exception payloads keep types, source order and stable references."""
import pytest

from pyfasm import PyFasmCompiler
from test_native_exception_propagation import assert_matches
from test_exception_messages import assert_failure


@pytest.mark.parametrize('kind', ['ValueError', 'KeyError', 'AssertionError', 'StopIteration', 'Exception'])
@pytest.mark.parametrize('arguments', ['12', '-9223372036854775808', 'True', 'False', 'None',
                                       '"one", "two"', '12, "detail", False, None, -4',
                                       '"", 0, True, "quotes \' and \\""'])
def test_scalar_args_text_repr_and_indexing(tmp_path, kind, arguments):
    assert_matches(tmp_path, '', f'''
    original = {kind}({arguments})
    try:
        raise original
    except Exception as error:
        print(error is original)
        print(str(error))
        print(repr(error))
        print(error.args)
        print(str(error.args))
        print(repr(error.args))
        print(len(error.args))
        for index in range(len(error.args)):
            item = error.args[index]
            print(item)
            print(str(item))
            print(repr(item))
            print(bool(item))
            print(not item)
            print(isinstance(item, int))
            print(isinstance(item, bool))
            print(isinstance(item, str))
            print(isinstance(item, object))
            print(isinstance(item, Exception))
            print(item == 1)
            print(item == "detail")
            print(item is None)
            print(item is True)
        print(error.args[-1])
    return 0
''')


def test_args_iteration_alias_and_forwarding(tmp_path):
    assert_matches(tmp_path, '', '''
    original = ValueError(1, "two", False, None)
    arguments = original.args
    for item in arguments:
        print(item)
        print(item == 1)
    alias = arguments[1]
    other = KeyError(alias, arguments[0], arguments[3])
    print(other.args)
    print(repr(other))
    print(str(other))
    print(other.args[0] == alias)
    print(arguments[False])
    print(arguments[True])
    return 0
''')


def test_scalar_comparison_and_text_matrix(tmp_path):
    assert_matches(tmp_path, '', '''
    error = ValueError(None, False, True, 0, 1, -7, "", "текст", "text")
    for left in error.args:
        for right in error.args:
            print(left == right)
            print(left != right)
        print(None is left)
        print(False is not left)
        print(1 == left)
        print("text" != left)
        print(isinstance(left, (int, str)))
        print(f"value={left}; repr={left!r}")
    empty = Exception()
    print(bool(empty.args))
    print(bool(error.args))
    print(f"{empty!r}: {error!r}")
    return 0
''')


@pytest.mark.parametrize('index', ['-9223372036854775808', '-4', '3', '9223372036854775807'])
def test_args_bounds_preserve_payload(tmp_path, index):
    assert_matches(tmp_path, '', f'''
    error = ValueError(1, None, "last")
    try:
        print(error.args[{index}])
    except IndexError as problem:
        print(problem.args)
    print(error.args)
    print(error.args[-3])
    print(error.args[-1])
    return 0
''')


def test_scalar_payload_across_imported_functions(tmp_path):
    (tmp_path / 'payloads.py').write_text('''
def make() -> Exception:
    return KeyError(7, "imported", False, None)

def relay(error: Exception):
    raise error
''', encoding='utf-8')
    assert_matches(tmp_path, 'from payloads import make, relay\n', '''
    original = make()
    try:
        relay(original)
    except LookupError as error:
        print(error is original)
        print(error.args)
        print(repr(error))
    return 0
''')


def test_args_evaluated_once_in_source_order_and_error_replaces_construction(tmp_path):
    assert_matches(tmp_path, '''
def number(value: int) -> int:
    print(value)
    return value
def text() -> str:
    print("text")
    return "detail"
def fail() -> int:
    print("fail")
    raise TypeError(42, "evaluation")
''', '''
    try:
        raise ValueError(number(1), text(), number(2))
    except ValueError as error:
        print(error.args)
    try:
        raise ValueError(number(3), fail(), number(4))
    except TypeError as error:
        print(error.args)
    return 0
''')


def test_payload_survives_cleanup_recursion_generator_and_reraise(tmp_path):
    assert_matches(tmp_path, '''
class Guard:
    def __enter__(self):
        return 1
    def __exit__(self, kind, value, traceback) -> bool:
        print(value.args)
        print(value.args[0] == 17)
        return False
def relay(depth: int, original: Exception):
    if depth:
        try:
            relay(depth - 1, original)
        finally:
            print(depth)
    else:
        with Guard():
            raise original
def broken(original: Exception):
    yield 1
    relay(3, original)
''', '''
    original = ValueError(17, "payload", None, True)
    try:
        print(list(broken(original)))
    except ValueError as error:
        print(error is original)
        saved = error
        try:
            raise
        except Exception as again:
            print(again is saved)
            print(again.args)
    print(saved.args)
    return 0
''')


@pytest.mark.parametrize('message', ['17', 'False', 'None'])
def test_scalar_assert_message_and_laziness(tmp_path, message):
    assert_matches(tmp_path, '''
def noise() -> int:
    print("message evaluated")
    return 42
''', f'''
    assert True, noise()
    try:
        assert False, {message}
    except AssertionError as error:
        print(error.args)
        print(str(error))
    try:
        assert False, noise()
    except AssertionError as error:
        print(error.args)
    return 0
''')


@pytest.mark.parametrize('kind,arguments,text', [
    ('ValueError', '17', '17'), ('KeyError', 'None', 'None'),
    ('ValueError', '17, "detail", False, None', "(17, 'detail', False, None)"),
    ('KeyError', '"a", "b"', "('a', 'b')"),
])
def test_terminal_text_uses_scalar_payload(tmp_path, kind, arguments, text):
    assert_failure(tmp_path, '', f'    raise {kind}({arguments})\n', kind, text)


@pytest.mark.parametrize('expression', [
    'ValueError(1.5)', 'ValueError([1])', 'ValueError((1,))', 'ValueError({"a": 1})',
    'OSError(17, "exists")', 'FileNotFoundError(2, "missing", "file", 5)',
    'ValueError(message="bad")', 'ValueError(*values)',
    'ValueError(9223372036854775808)', 'ValueError(-9223372036854775809)',
])
@pytest.mark.parametrize('strict', [False, True])
def test_unsupported_payloads_are_diagnosed(tmp_path, expression, strict):
    entry = tmp_path / 'main.py'
    entry.write_text(f'def main():\n    values = [1]\n    raise {expression}\n', encoding='utf-8')
    ok, report = PyFasmCompiler().check_file(str(entry), strict=strict)
    assert not ok
    assert any(d.code == 'E3005' for d in report.errors)


@pytest.mark.parametrize('operation', [
    'print(item + 1)', 'print(-item)', 'print(item[0])', 'print(item.upper())',
    'print(item or "fallback")', 'print(item if True else 1)', 'print(item is scalar)',
    'values = [item]', 'item = 12', 'item += 1', 'del item', 'return item',
    'print(arguments == (1, "two"))', 'print(arguments[:])', 'del arguments',
    'print(int(item))', 'print(len(item))', 'print([item for index in range(1)])',
    'item()', 'arguments()', 'print("value", sep=item)',
    'print("value", end=arguments)',
])
@pytest.mark.parametrize('strict', [False, True])
def test_tagged_payload_boundaries_are_diagnosed(tmp_path, operation, strict):
    entry = tmp_path / 'main.py'
    entry.write_text('def main():\n    scalar = 1\n    error = ValueError(1, "two")\n    arguments = error.args\n'
                     '    item = arguments[0]\n    ' + operation + '\n', encoding='utf-8')
    ok, report = PyFasmCompiler().check_file(str(entry), strict=strict)
    assert not ok
    assert any(d.code == 'E3005' for d in report.errors)


@pytest.mark.parametrize('name', ['print', 'str', 'repr', 'bool', 'isinstance', 'len'])
@pytest.mark.parametrize('keyword', [False, True])
def test_payload_cannot_escape_through_user_call(tmp_path, name, keyword):
    entry = tmp_path / 'main.py'
    argument = 'value=item' if keyword else 'item'
    entry.write_text(f'def {name}(value: int):\n    return value + 1\n\n'
                     'def main():\n    error = ValueError(42)\n    item = error.args[0]\n'
                     f'    {name}({argument})\n', encoding='utf-8')
    ok, report = PyFasmCompiler().check_file(str(entry))
    assert not ok
    assert any(d.code == 'E3005' for d in report.errors)
