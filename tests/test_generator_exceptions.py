"""Differential tests for generated iterator error/status boundaries."""
import pytest

from test_native_exception_propagation import assert_matches


DEFINITIONS = '''
def failed():
    raise ValueError
def broken():
    yield 1
    failed()
    yield 2
def empty():
    if False:
        yield 9
def stopped():
    yield 1
    raise StopIteration
def numbers():
    yield 0
    yield 3
'''


@pytest.mark.parametrize('consume', [
    'for value in g:\n            print(value)',
    'print(list(g))', 'print(tuple(g))', 'print(sum(g))',
    'print(any(g))\n        print(next(g))', 'print(all(g))',
    'print(min(g))', 'print(max(g))', 'print(sorted(g))',
    'print(next(g))\n        print(next(g, 99))',
])
def test_error_propagates_and_closes_generator(tmp_path, consume):
    assert_matches(tmp_path, DEFINITIONS, f'''
    g = broken()
    try:
        {consume}
        print("wrong success")
    except ValueError:
        print("caught generator error")
    print(next(g, 77))
    print(next(g, 88))
    return 0
''')


def test_exhaustion_default_pep479_and_independent_generators(tmp_path):
    assert_matches(tmp_path, DEFINITIONS, '''
    g = empty()
    try:
        print(next(g))
    except StopIteration:
        print("empty stopped")
    print(next(g, 25))
    other = numbers()
    g2 = stopped()
    print(next(g2))
    try:
        print(next(g2, 99))
    except RuntimeError:
        print("PEP 479")
    print(next(g2, 42))
    print(list(other))
    print(list(empty()))
    print(sum(numbers()))
    return 0
''')


def test_generator_error_unwinds_caller_finally_and_with(tmp_path):
    assert_matches(tmp_path, DEFINITIONS + '''
class Guard:
    def __enter__(self) -> int:
        print("enter")
        return 0
    def __exit__(self, a, b, c) -> bool:
        print("exit")
        return False
def collect():
    with Guard():
        try:
            return 5 + sum(broken())
        finally:
            print("finally")
''', '''
    for index in range(4):
        try:
            print(collect())
        except ValueError:
            print("caught")
    print(sum(numbers()))
    return 0
''')


def test_generator_local_handler_without_suspension_and_nested_consumption(tmp_path):
    assert_matches(tmp_path, DEFINITIONS + '''
def recovered():
    try:
        failed()
    except ValueError:
        print("recovered")
    yield 7
    print(sum(broken()))
    yield 8
''', '''
    g = recovered()
    print(next(g))
    try:
        print(next(g))
    except ValueError:
        print("nested error")
    print(next(g, 90))
    return 0
''')
