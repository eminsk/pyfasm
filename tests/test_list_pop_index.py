import subprocess

import pytest

from pyfasm import PyFasmCompiler
from test_native_exception_propagation import assert_matches


def test_pop_index_preserves_order_and_nested_receiver(tmp_path):
    source = '''
def main():
    values = [10, 20, 30, 40, 50]
    a = values.pop(1)
    b = values.pop(-2)
    c = values.pop(0)
    d = values.pop()
    print(a, b, c, d, len(values), values[0])
    nested = [[1, 2, 3], [4, 5, 6]]
    value = nested[1].pop(0)
    print(value, len(nested[1]), nested[1][0], nested[1][1])
    return 0
'''
    entry = tmp_path / 'main.py'
    entry.write_text(source)
    ok, binary, log = PyFasmCompiler().compile_file(str(entry), strict=True, keep_asm=False)
    assert ok, log
    result = subprocess.run([binary], capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == ['20 40 10 50 1 30', '4 2 5 6']


@pytest.mark.parametrize('items', ['[]', '[10, 20, 30]'])
@pytest.mark.parametrize('argument', ['', '0', '-1', '3', '-4', '9223372036854775807', '-9223372036854775808', 'True', 'False'])
def test_pop_bounds_and_error_objects(tmp_path, items, argument):
    assert_matches(tmp_path, '', f'''
    values = {items}
    try:
        print(values.pop({argument}))
    except IndexError as error:
        print(str(error))
        print(repr(error))
        print(error.args)
        saved = error
        try:
            raise
        except LookupError as again:
            print(again is saved)
    print(values)
    return 0
''')


@pytest.mark.parametrize('argument', ['1.5', '"zero"', 'None', '[]', '()', '{}', '{1}'])
@pytest.mark.parametrize('items', ['[]', '[10, 20]'])
def test_pop_non_integer_index_before_empty_check(tmp_path, argument, items):
    assert_matches(tmp_path, '', f'''
    values = {items}
    try:
        values.pop({argument})
    except TypeError as error:
        print(str(error))
        print(error.args)
    print(values)
    return 0
''')


def test_pop_evaluation_order_current_length_and_cleanup(tmp_path):
    assert_matches(tmp_path, '''
values = [10, 20, 30]
class Guard:
    def __enter__(self) -> int:
        print("enter")
        return 1
    def __exit__(self, a, b, c) -> bool:
        print("exit")
        return False
def receiver() -> list[int]:
    print("receiver")
    return values
def index() -> int:
    print("index")
    print(values.pop())
    return -1
def fail() -> int:
    print("failed index")
    raise ValueError("index failure")
''', '''
    print(receiver().pop(index()))
    print(values)
    try:
        receiver().pop(fail())
    except ValueError as error:
        print(error.args)
    try:
        with Guard():
            print(1 + receiver().pop(50))
    except IndexError as error:
        print(error.args)
    print(values)
    return 0
''')


@pytest.mark.parametrize('call', ['values.pop(0, 1)', 'values.pop(index=0)', 'values.pop(*indices)'])
@pytest.mark.parametrize('strict', [False, True])
def test_invalid_pop_binding_is_diagnosed(tmp_path, call, strict):
    entry = tmp_path / 'main.py'
    entry.write_text(f'def main():\n    values = [1, 2]\n    indices = [0]\n    {call}\n', encoding='utf-8')
    ok, report = PyFasmCompiler().check_file(str(entry), strict=strict)
    assert not ok
    assert any(d.code == 'E3004' for d in report.errors)


def test_custom_pop_index_is_explicitly_unsupported(tmp_path):
    entry = tmp_path / 'main.py'
    entry.write_text('''
class Index:
    def __index__(self) -> int:
        return 0
def main():
    values = [1, 2]
    values.pop(Index())
''', encoding='utf-8')
    ok, report = PyFasmCompiler().check_file(str(entry))
    assert not ok
    assert any(d.code == 'E3005' for d in report.errors)


def test_dynamic_pop_index_is_explicitly_unsupported(tmp_path):
    entry = tmp_path / 'main.py'
    entry.write_text('''
def remove(index):
    values = [10, 20]
    return values.pop(index)
def main():
    print(remove("zero"))
''', encoding='utf-8')
    ok, report = PyFasmCompiler().check_file(str(entry))
    assert not ok
    assert any(d.code == 'E3005' for d in report.errors)
