"""Context exits receive checked exception values instead of zero placeholders."""
import subprocess

import pytest

from pyfasm import PyFasmCompiler
from test_native_exception_propagation import assert_matches


INSPECTOR = '''
class Inspector:
    def __enter__(self) -> int:
        print("enter")
        return 7
    def __exit__(self, kind, value, traceback) -> bool:
        print(kind is None)
        print(kind is ValueError)
        print(ZeroDivisionError is kind)
        print(kind != TypeError)
        print(value is None)
        print(str(value))
        print(repr(value))
        print(value)
        print(value or None)
        print(value and None)
        print(None if value is None else value)
        print(isinstance(value, Exception))
        if value is not None:
            print(value.args)
        return False
'''


@pytest.mark.parametrize('operation', ['pass', 'raise ValueError("body")', 'zero = 0\n            print(5 // zero)'])
def test_exit_type_value_and_none_match_cpython(tmp_path, operation):
    assert_matches(tmp_path, INSPECTOR, f'''
    try:
        with Inspector():
            {operation}
    except Exception as error:
        print(error.args)
    return 0
''')


def test_exit_suppression_by_type_and_payload(tmp_path):
    assert_matches(tmp_path, '''
class Selective:
    def __enter__(self):
        return 1
    def __exit__(self, kind, value, traceback) -> bool:
        if kind is ValueError:
            return value.args[0] == "suppress"
        return False
''', '''
    with Selective():
        raise ValueError("suppress")
    print("suppressed")
    try:
        with Selective():
            raise ValueError("propagate")
    except ValueError as error:
        print(error.args)
    try:
        with Selective():
            raise TypeError("other")
    except TypeError as error:
        print(error.args)
    return 0
''')


def test_same_object_reaches_exit_and_handler_through_recursion(tmp_path):
    assert_matches(tmp_path, '''
def observe(value: Exception):
    print(value.args)
class Relay:
    def __enter__(self):
        return 1
    def __exit__(self, kind, value, traceback) -> bool:
        if value is not None:
            alias = value
            observe(alias)
            try:
                raise alias
            except ValueError as caught:
                print(caught is value)
            raise value
        return False
def recurse(depth: int, error: Exception):
    if depth:
        return recurse(depth - 1, error)
    with Relay():
        raise error
''', '''
    original = ValueError("original")
    try:
        recurse(3, original)
    except ValueError as caught:
        print(caught is original)
        print(caught.args)
    return 0
''')


def test_nested_exit_sees_replacement_and_suppression(tmp_path):
    assert_matches(tmp_path, '''
class Outer:
    def __enter__(self):
        return 1
    def __exit__(self, kind, value, traceback) -> bool:
        print(kind is TypeError)
        print(value)
        return False
class Replace:
    def __enter__(self):
        return 2
    def __exit__(self, kind, value, traceback) -> bool:
        print(kind is ValueError)
        print(value.args)
        raise TypeError("replacement")
class Suppress:
    def __enter__(self):
        return 3
    def __exit__(self, kind, value, traceback) -> bool:
        print(value)
        return True
''', '''
    try:
        with Outer(), Replace():
            raise ValueError("original")
    except TypeError as caught:
        print(caught.args)
    with Outer(), Suppress():
        raise ValueError("suppressed")
    return 0
''')


def test_normal_transfers_receive_none_even_in_active_handler(tmp_path):
    assert_matches(tmp_path, INSPECTOR + '''
def returned() -> int:
    with Inspector():
        return 19
''', '''
    print(returned())
    for index in range(2):
        with Inspector():
            if index == 0:
                continue
            break
    try:
        raise ValueError("active outside with")
    except ValueError:
        with Inspector():
            pass
    return 0
''')


def test_args_on_none_raise_checked_attribute_error(tmp_path):
    assert_matches(tmp_path, '''
class InspectNone:
    def __enter__(self):
        return 1
    def __exit__(self, kind, value, traceback) -> bool:
        print(value.args)
        return False
''', '''
    try:
        with InspectNone():
            pass
    except AttributeError as error:
        print(error.args)
    return 0
''')


@pytest.mark.parametrize('annotations', [False, True])
def test_direct_exit_call_none_and_explicit_exception(tmp_path, annotations):
    definitions = INSPECTOR.replace('kind, value, traceback', 'kind: float, value: float, traceback') if annotations else INSPECTOR
    assert_matches(tmp_path, definitions, '''
    guard = Inspector()
    print(guard.__exit__(None, None, None))
    error = ValueError("direct")
    print(guard.__exit__(ValueError, error, None))
    return 0
''')


def test_raise_none_from_exit_replaces_pending_transfer(tmp_path):
    assert_matches(tmp_path, '''
class Guard:
    def __enter__(self):
        return 1
    def __exit__(self, kind, value, traceback) -> bool:
        raise value
def returned() -> int:
    with Guard():
        return 17
''', '''
    try:
        returned()
    except TypeError as error:
        print(error.args)
    return 0
''')


def test_inherited_and_polymorphic_exits_receive_same_error(tmp_path):
    assert_matches(tmp_path, '''
class Base:
    def __enter__(self):
        return 1
    def __exit__(self, kind, value, traceback) -> bool:
        print("base")
        print(kind is ValueError)
        print(value)
        return False
class Inherited(Base):
    pass
class Derived(Base):
    def __exit__(self, kind, value, traceback) -> bool:
        print("derived")
        print(kind is ValueError)
        print(value.args)
        return True
def run(guard: Base):
    with guard:
        raise ValueError("dispatch")
''', '''
    try:
        run(Inherited())
    except ValueError as error:
        print(error.args)
    run(Derived())
    return 0
''')


def test_generator_error_reaches_inspecting_exit_before_handler(tmp_path):
    assert_matches(tmp_path, INSPECTOR + '''
def broken(error: Exception):
    yield 1
    raise error
''', '''
    original = ValueError("generator")
    generator = broken(original)
    try:
        with Inspector():
            print(list(generator))
    except ValueError as error:
        print(error is original)
    print(next(generator, 77))
    return 0
''')


def test_enter_failure_is_delivered_only_to_previous_exit(tmp_path):
    assert_matches(tmp_path, INSPECTOR + '''
class BadEntry:
    def __enter__(self):
        raise ValueError("entry failed")
    def __exit__(self, kind, value, traceback) -> bool:
        print("wrong failed entry exit")
        return True
''', '''
    try:
        with Inspector(), BadEntry():
            print("wrong body")
    except ValueError as error:
        print(error.args)
    return 0
''')


def test_exit_local_handler_can_still_reraise_its_own_error(tmp_path):
    assert_matches(tmp_path, '''
class Guard:
    def __enter__(self):
        return 1
    def __exit__(self, kind, value, traceback) -> bool:
        try:
            raise TypeError("exit local")
        except TypeError as local:
            print(local.args)
            raise
''', '''
    try:
        with Guard():
            raise ValueError("body")
    except TypeError as error:
        print(error.args)
    return 0
''')


def test_imported_context_protocol_receives_exception_values(tmp_path):
    (tmp_path / 'guards.py').write_text(INSPECTOR, encoding='utf-8')
    assert_matches(tmp_path, 'from guards import Inspector\n', '''
    with Inspector():
        pass
    try:
        with Inspector():
            raise ValueError("imported")
    except ValueError as error:
        print(error.args)
    return 0
''')


@pytest.mark.parametrize('operation', ['print(traceback)', 'print(kind)', 'alias = kind', 'return kind < ValueError', 'kind = 0',
                                       'print(value == 0)', 'print(value == "text")', 'del value', 'return value',
                                       'print(value or "fallback")', 'print(value if True else "fallback")',
                                       'print(value[0])', 'value()', 'print([value for index in range(1)])'])
@pytest.mark.parametrize('strict', [False, True])
def test_unsupported_exit_class_and_traceback_operations_diagnosed(tmp_path, operation, strict):
    entry = tmp_path / 'main.py'
    entry.write_text(f'''
class Guard:
    def __enter__(self):
        return 1
    def __exit__(self, kind, value, traceback) -> bool:
        {operation}
        return False
def main():
    with Guard():
        pass
''', encoding='utf-8')
    ok, report = PyFasmCompiler().check_file(str(entry), strict=strict)
    assert not ok
    assert any(d.code == 'E3005' for d in report.errors)


def test_file_error_object_is_presented_to_exit(tmp_path):
    entry = tmp_path / 'main.py'
    missing = tmp_path / 'missing.txt'
    entry.write_text(f'''
class Guard:
    def __enter__(self):
        return 1
    def __exit__(self, kind, value, traceback) -> bool:
        print(value.args)
        print(value is None)
        return True
def main():
    with Guard():
        open({str(missing)!r})
    return 0
if __name__ == '__main__':
    main()
''', encoding='utf-8')
    ok, binary, log = PyFasmCompiler().compile_file(str(entry), strict=True)
    assert ok, log
    actual = subprocess.run([binary], capture_output=True, text=True, timeout=10)
    assert actual.returncode == 0
    assert actual.stdout == "(2, 'No such file or directory')\nFalse\n"
    assert actual.stderr == ''
