"""Implicit native errors expose checked objects, messages and string args."""
import subprocess

import pytest

from pyfasm import PyFasmCompiler
from test_native_exception_propagation import assert_matches


@pytest.mark.parametrize('operator', ['/', '//', '%'])
@pytest.mark.parametrize('left,zero', [
    ('25', '0'), ('-25', 'False'), ('True', '0'),
    ('25.0', '0'), ('25', '0.0'), ('25', '-0.0'),
    ('25.0', '-0.0'),
])
def test_division_error_object_matches_cpython(tmp_path, operator, left, zero):
    assert_matches(tmp_path, '', f'''
    numerator = {left}
    zero = {zero}
    try:
        print(numerator {operator} zero)
        print("wrong successful division")
    except ArithmeticError as error:
        print(str(error))
        print(repr(error))
        print(error.args)
        print(error.args[0])
        print(isinstance(error, ZeroDivisionError))
        print(isinstance(error, Exception))
        saved = error
        try:
            raise
        except ZeroDivisionError as again:
            print(saved is again)
    print(saved.args)
    return 0
''')


def test_error_object_survives_recursion_context_cleanup_and_generator(tmp_path):
    assert_matches(tmp_path, '''
class Guard:
    def __enter__(self) -> int:
        print("enter")
        return 1
    def __exit__(self, a, b, c) -> bool:
        print("exit")
        return False
def recurse(depth: int, zero: int):
    if depth:
        try:
            return 10 + recurse(depth - 1, zero)
        finally:
            print(depth)
    return 5 // zero
def broken():
    yield 1
    with Guard():
        recurse(3, 0)
''', '''
    generator = broken()
    try:
        print(list(generator))
    except ZeroDivisionError as error:
        saved = error
        print(error.args)
    print(next(generator, 99))
    try:
        raise saved
    except ArithmeticError as error:
        print(saved is error)
        print(str(error))
    return 0
''')


def test_division_evaluation_order_and_replacement_error(tmp_path):
    assert_matches(tmp_path, '''
def left() -> int:
    print("left")
    return 10
def zero() -> int:
    print("zero")
    return 0
def replacement() -> int:
    print("replacement")
    raise ValueError("evaluation failed")
''', '''
    try:
        print(left() // zero())
    except ZeroDivisionError as error:
        print(str(error))
    try:
        print(left() // replacement())
    except ValueError as error:
        print(error.args)
    return 0
''')


def test_deleted_exception_reference_has_unbound_object(tmp_path):
    assert_matches(tmp_path, '', '''
    try:
        raise ValueError("first")
    except ValueError as error:
        saved = error
    try:
        print(error)
    except UnboundLocalError as problem:
        print(problem.args)
        print(str(problem))
        print(isinstance(problem, NameError))
    del saved
    try:
        print(saved)
    except NameError as problem:
        print(problem.args)
    return 0
''')


def test_inactive_reraise_has_runtime_error_object(tmp_path):
    assert_matches(tmp_path, '''
def reraise():
    raise
''', '''
    try:
        reraise()
    except RuntimeError as error:
        print(str(error))
        print(error.args)
    return 0
''')


def test_generator_exhaustion_has_empty_args_without_stale_message(tmp_path):
    assert_matches(tmp_path, '''
def empty():
    if False:
        yield 9
''', '''
    try:
        raise ValueError("must not leak")
    except ValueError:
        print("handled")
    generator = empty()
    for index in range(2):
        try:
            next(generator)
        except StopIteration as error:
            print(error.args)
            print(str(error))
            print(repr(error))
    print(next(generator, 42))
    return 0
''')


@pytest.mark.parametrize('operator,left,expected', [
    ('/', '5', 'division by zero'),
    ('//', '5', 'integer division or modulo by zero'),
    ('%', '5', 'integer modulo by zero'),
    ('/', '5.0', 'float division by zero'),
    ('//', '5.0', 'float floor division by zero'),
    ('%', '5.0', 'float modulo'),
])
@pytest.mark.parametrize('target_version', ['3.10', '3.14', '3.15'])
def test_zero_division_message_uses_selected_python_version(tmp_path, operator, left, expected, target_version):
    entry = tmp_path / 'main.py'
    entry.write_text(f'''
def main():
    zero = 0
    try:
        print({left} {operator} zero)
    except ZeroDivisionError as error:
        print(str(error))
    return 0
if __name__ == '__main__':
    main()
''', encoding='utf-8')
    ok, binary, log = PyFasmCompiler(py_version=target_version).compile_file(str(entry), strict=True)
    assert ok, log
    result = subprocess.run([binary], capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, result
    assert result.stderr == ''
    assert result.stdout == ('division by zero' if target_version == '3.15' else expected) + '\n'


ITERATORS = '''
class Counter:
    def __init__(self):
        self.value = 0
    def __iter__(self):
        return self
    def __next__(self) -> int:
        self.value += 1
        if self.value > 2:
            try:
                raise StopIteration("counter finished")
            finally:
                print("counter cleanup")
        return self.value
class BadIterator:
    def __iter__(self):
        return self
    def __next__(self) -> int:
        zero = 0
        return 5 // zero
'''


def test_custom_next_preserves_stop_object_and_default_only_consumes_exhaustion(tmp_path):
    assert_matches(tmp_path, ITERATORS, '''
    iterator = Counter()
    print(next(iterator))
    print(next(iterator))
    try:
        next(iterator)
    except StopIteration as error:
        print(error.args)
        saved = error
        try:
            raise
        except StopIteration as again:
            print(again is saved)
    print(next(iterator, 77))
    try:
        iterator.__next__()
    except StopIteration as error:
        print(str(error))
    return 0
''')


def test_for_consumes_only_exhaustion_after_iterator_cleanup(tmp_path):
    assert_matches(tmp_path, ITERATORS, '''
    for value in Counter():
        print(value)
    else:
        print("normal exhaustion")
    try:
        for value in BadIterator():
            print("wrong bad iterator body")
        else:
            print("wrong bad iterator else")
    except ZeroDivisionError as error:
        print(error.args)
    bad = BadIterator()
    try:
        print(next(bad, 99))
    except ZeroDivisionError as error:
        print(str(error))
    return 0
''')


def test_nested_custom_iterators_keep_exhaustion_local(tmp_path):
    assert_matches(tmp_path, ITERATORS + '''
class Outer:
    def __init__(self):
        self.value = 0
    def __iter__(self):
        return self
    def __next__(self) -> int:
        for inner in Counter():
            print(inner)
        self.value += 1
        if self.value > 2:
            raise StopIteration
        return self.value + 10
''', '''
    for value in Outer():
        print(value)
    print("outer complete")
    other = Counter()
    print(next(other, 88))
    return 0
''')


@pytest.mark.parametrize('operand', ['12', 'False', 'None', '1.5', '"text"', '[1]', '(1,)', '{1: 2}', '{1}'])
def test_next_non_iterator_has_type_error_object(tmp_path, operand):
    assert_matches(tmp_path, '', f'''
    try:
        next({operand}, 99)
    except TypeError as error:
        print(str(error))
        print(error.args)
    return 0
''')


def test_next_invalid_operand_still_evaluates_default_first(tmp_path):
    assert_matches(tmp_path, '''
def default_value() -> int:
    print("default evaluated")
    raise ValueError("default error")
''', '''
    try:
        next(12, default_value())
    except ValueError as error:
        print(error.args)
    return 0
''')


@pytest.mark.parametrize('call', ['next()', 'next(generator, 1, 2)', 'next(generator, default=3)'])
@pytest.mark.parametrize('strict', [False, True])
def test_invalid_next_binding_is_diagnosed(tmp_path, call, strict):
    entry = tmp_path / 'main.py'
    entry.write_text(f'''
def values():
    yield 1
def main():
    generator = values()
    {call}
''', encoding='utf-8')
    ok, report = PyFasmCompiler().check_file(str(entry), strict=strict)
    assert not ok
    assert any(d.code == 'E3004' for d in report.errors)
