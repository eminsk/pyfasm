"""Match builtin error tags and preserve cleanup order across native frames."""
import pytest

from test_native_exception_propagation import assert_matches


def test_first_matching_handler_subclasses_and_tuple(tmp_path):
    assert_matches(tmp_path, '''
def divide(zero: int) -> int:
    return 17 // zero
def raised():
    raise ValueError
''', '''
    try:
        divide(0)
    except ValueError:
        print("wrong value error")
    except ArithmeticError:
        print("caught arithmetic")
    except ZeroDivisionError:
        print("wrong second handler")
    else:
        print("wrong else")
    finally:
        print("cleanup division")
    try:
        raised()
    except (TypeError, ValueError):
        print("caught tuple")
    except Exception:
        print("wrong broad handler")
    try:
        raise NotImplementedError()
    except RuntimeError:
        print("caught runtime subclass")
    try:
        raise KeyError
    except LookupError:
        print("caught lookup subclass")
    try:
        raise BaseException
    except Exception:
        print("wrong Exception")
    except BaseException:
        print("caught BaseException")
    return 0
''')


def test_finally_unmatched_handler_orelse_and_replacing_error(tmp_path):
    assert_matches(tmp_path, '''
def inner():
    try:
        raise ValueError
    except TypeError:
        print("wrong inner handler")
    finally:
        print("inner cleanup")
def cleanup_error():
    try:
        raise ValueError
    finally:
        print("cleanup replaces error")
        raise TypeError
''', '''
    try:
        inner()
    except ValueError:
        print("outer caught")
    try:
        cleanup_error()
    except ValueError:
        print("wrong old error")
    except TypeError:
        print("caught replacement")
    try:
        try:
            print("successful body")
        except TypeError:
            print("wrong handler")
        else:
            raise ValueError
        finally:
            print("else cleanup")
    except ValueError:
        print("caught else")
    return 0
''')


def test_local_reraise_preserves_tag_through_calls_and_finally(tmp_path):
    assert_matches(tmp_path, '''
def successful() -> int:
    return 42
def inner():
    try:
        raise ValueError
    except ValueError:
        print(successful())
        try:
            raise TypeError
        except TypeError:
            print("nested error handled")
        raise
    finally:
        print("reraise cleanup")
def pending():
    try:
        raise KeyError
    finally:
        print(successful())
        raise
''', '''
    try:
        inner()
    except TypeError:
        print("wrong nested tag")
    except ValueError:
        print("caught original tag")
    try:
        pending()
    except KeyError:
        print("caught pending tag")
    return 0
''')


@pytest.mark.parametrize('kind,handler', [
    ('AssertionError', 'Exception'), ('ZeroDivisionError', 'ArithmeticError'),
    ('KeyError', 'LookupError'), ('IndexError', 'LookupError'),
    ('NotImplementedError', 'RuntimeError'), ('TypeError', 'TypeError'),
    ('StopIteration', 'Exception'), ('BaseException', 'BaseException'),
])
def test_explicit_builtin_class_raise(tmp_path, kind, handler):
    assert_matches(tmp_path, f'def fail():\n    raise {kind}\n', f'''
    try:
        fail()
    except {handler}:
        print("caught")
    print("done")
    return 0
''')


@pytest.mark.filterwarnings("ignore:'return' in a 'finally' block:SyntaxWarning")
def test_return_from_finally_suppresses_pending_error(tmp_path):
    assert_matches(tmp_path, '''
def suppress() -> int:
    try:
        raise ValueError
    finally:
        return 27
''', '''
    print(suppress())
    return 0
''')


def test_error_in_handler_runs_finally_before_outer_handler(tmp_path):
    assert_matches(tmp_path, '''
def fail():
    raise TypeError
def inner():
    try:
        raise ValueError
    except ValueError:
        print("handler entered")
        fail()
        print("unreachable")
    finally:
        print("handler cleanup")
''', '''
    try:
        inner()
    except TypeError:
        print("outer caught replacement")
    return 0
''')


def test_iterator_exhaustion_runs_finally_before_protocol_flag(tmp_path):
    assert_matches(tmp_path, '''
def exhausted():
    raise StopIteration
class Counter:
    def __init__(self):
        self.value = 0
    def __iter__(self):
        return self
    def __next__(self) -> int:
        self.value += 1
        if self.value > 2:
            try:
                exhausted()
            finally:
                print("iterator cleanup")
        return self.value
''', '''
    for value in Counter():
        print(value)
    print("finished")
    return 0
''')
