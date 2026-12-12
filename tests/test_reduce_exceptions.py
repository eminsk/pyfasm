"""Native reduce must stop at the failing callback and preserve its error."""
import pytest

from pyfasm import PyFasmCompileError, PyFasmCompiler
from test_native_exception_propagation import assert_matches


@pytest.mark.parametrize('closure', [False, True])
@pytest.mark.parametrize('initial', ['', ', 10'])
@pytest.mark.parametrize('gui', [False, True])
def test_reduce_callback_error_and_recovery(tmp_path, closure, initial, gui):
    definitions = ('import tkinter\n' if gui else '') + '''
from functools import reduce

def reraise():
    raise

def make(limit: int):
    def step(acc: int, item: int) -> int:
        print(item)
        if item == limit:
            reraise()
        return acc + item
    return step

def plain(acc: int, item: int) -> int:
    print(item)
    if item == 3:
        reraise()
    return acc + item

def add(acc: int, item: int) -> int:
    return acc + item
'''
    callback = 'make(3)' if closure else 'plain'
    assert_matches(tmp_path, definitions, f'''
    original = ValueError(17, "reduce", False, None)
    try:
        raise original
    except ValueError:
        callback = {callback}
        try:
            print(100 + reduce(callback, [1, 2, 3, 4]{initial}))
        except ValueError as error:
            print(error is original)
            print(error.args)
        print(reduce(add, [1, 2, 3, 4]))
        print(reduce(add, [7]))
        print(reduce(add, [], 23))
        try:
            reraise()
        except ValueError as again:
            print(again is original)
    return 0
''')


@pytest.mark.parametrize('sequence', ['[]', '[4]', '[1, 2, 3]'])
@pytest.mark.parametrize('initial', ['', ', 0', ', 17'])
def test_reduce_empty_singleton_and_success(tmp_path, sequence, initial):
    assert_matches(tmp_path, '''
from functools import reduce
def add(a: int, b: int) -> int:
    print(a)
    print(b)
    return a + b
''', f'''
    try:
        print(reduce(add, {sequence}{initial}))
    except TypeError as error:
        print(error.args)
        print(str(error))
    print("after")
    return 0
''')


@pytest.mark.parametrize('failure', ['none', 'callable', 'sequence', 'initial'])
def test_reduce_argument_order_and_failures(tmp_path, failure):
    assert_matches(tmp_path, f'''
from functools import reduce
def add(a: int, b: int) -> int:
    return a + b
def get_callable():
    print("callable")
    if {failure == 'callable'}:
        raise ValueError("callable")
    return add
def get_sequence() -> list[int]:
    print("sequence")
    if {failure == 'sequence'}:
        raise ValueError("sequence")
    return [1, 2, 3]
def get_initial() -> int:
    print("initial")
    if {failure == 'initial'}:
        raise ValueError("initial")
    return 10
''', '''
    try:
        print(reduce(get_callable(), get_sequence(), get_initial()))
    except ValueError as error:
        print(error.args)
    print("after")
    return 0
''')


def test_reduce_closure_success_and_new_error(tmp_path):
    assert_matches(tmp_path, '''
from functools import reduce
def make(offset: int):
    def add(a: int, b: int) -> int:
        return a + b + offset
    return add
def fail(a: int, b: int) -> int:
    print(b)
    raise KeyError("callback")
''', '''
    print(reduce(make(7), [1, 2, 3], 10))
    try:
        print(reduce(fail, [1, 2, 3]))
    except KeyError as error:
        print(error.args)
        print(str(error))
    print(reduce(make(2), [1, 2, 3]))
    return 0
''')


@pytest.mark.parametrize('strict', [False, True])
@pytest.mark.parametrize('expression', [
    'reduce()',
    'reduce(add)',
    'reduce(add, (1, 2))',
    'reduce(add, "abc")',
    'reduce(add, [1], 0, 1)',
    'reduce(add, [1], initial=0)',
])
def test_reduce_unsupported_forms_are_diagnosed(strict, expression):
    source = '''
from functools import reduce
def add(a: int, b: int) -> int:
    return a + b
def main():
    print(EXPRESSION)
'''.replace('EXPRESSION', expression)
    with pytest.raises(PyFasmCompileError) as failure:
        PyFasmCompiler().compile_source_to_asm(source, strict=strict)
    assert 'E3005' in str(failure.value)
