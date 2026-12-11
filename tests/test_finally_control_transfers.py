"""Control transfers must run crossed cleanup regions in Python order."""
import pytest

from test_native_exception_propagation import assert_matches

pytestmark = pytest.mark.filterwarnings('ignore:.*finally.*:SyntaxWarning')


def test_return_value_is_evaluated_once_before_nested_cleanup(tmp_path):
    assert_matches(tmp_path, '''
def mark(value: int) -> int:
    print(value)
    return value
def run() -> int:
    try:
        try:
            return mark(7)
        finally:
            mark(8)
    finally:
        mark(9)
''', '''
    print(run())
    return 0
''')


def test_finally_return_and_error_override_pending_return(tmp_path):
    assert_matches(tmp_path, '''
def override() -> int:
    try:
        return 1
    finally:
        return 2
def fail() -> int:
    try:
        return 3
    except TypeError:
        print("wrong own handler")
    finally:
        raise TypeError
''', '''
    print(override())
    try:
        print(fail())
    except TypeError:
        print("outer handler")
    return 0
''')


def test_return_expression_error_is_handled_before_cleanup(tmp_path):
    assert_matches(tmp_path, '''
def fail() -> int:
    raise ValueError
def run() -> int:
    try:
        return fail()
    except ValueError:
        print("caught return expression")
        return 12
    finally:
        print("cleanup")
''', '''
    print(run())
    return 0
''')


def test_break_continue_and_loop_else(tmp_path):
    assert_matches(tmp_path, '', '''
    for index in range(5):
        try:
            print(index)
            if index == 0:
                continue
            if index == 2:
                break
        finally:
            print(index + 10)
    else:
        print("wrong for else")
    index = 0
    while index < 3:
        index += 1
        try:
            continue
        finally:
            print(index + 20)
    else:
        print("while else")
    return 0
''')


def test_break_inside_contained_loop_does_not_leave_finally_region(tmp_path):
    assert_matches(tmp_path, '', '''
    try:
        for index in range(3):
            if index == 1:
                break
            continue
        print("still in try")
    finally:
        print("cleanup once")
    return 0
''')


def test_cleanup_uses_lexical_outer_loop_after_abandoning_inner_loop(tmp_path):
    assert_matches(tmp_path, '''
def run() -> int:
    for outer in range(3):
        try:
            for inner in range(3):
                return 10
        finally:
            print(outer)
            break
    return 99
''', '''
    print(run())
    return 0
''')


def test_finally_continue_overrides_break(tmp_path):
    assert_matches(tmp_path, '', '''
    for index in range(3):
        try:
            break
        finally:
            print(index)
            continue
    else:
        print("normal loop completion")
    return 0
''')


def test_cancelled_nested_return_does_not_overwrite_outer_return(tmp_path):
    assert_matches(tmp_path, '''
def run() -> int:
    try:
        return 1
    finally:
        for index in range(1):
            try:
                return 2
            finally:
                break
        print("outer return still pending")
''', '''
    print(run())
    return 0
''')


def test_return_from_handler_clears_its_active_exception_before_finally(tmp_path):
    assert_matches(tmp_path, '''
def run() -> int:
    try:
        raise ValueError
    except ValueError:
        return 11
    finally:
        try:
            raise
        except RuntimeError:
            print("no active exception")
        except ValueError:
            print("active exception")
''', '''
    print(run())
    return 0
''')


def test_mutable_return_retains_identity_during_cleanup(tmp_path):
    assert_matches(tmp_path, '''
def run() -> list[int]:
    items = [1]
    try:
        return items
    finally:
        items.append(2)
''', '''
    items = run()
    print(len(items))
    print(items[0])
    print(items[1])
    return 0
''')


def test_return_from_container_loop_restores_cleanup_stack(tmp_path):
    assert_matches(tmp_path, '''
def run() -> int:
    try:
        for value in [4, 5, 6]:
            return value
    finally:
        print("container cleanup")
    return 0
''', '''
    print(run())
    return 0
''')


def test_break_from_handler_and_continue_from_else_run_cleanup(tmp_path):
    assert_matches(tmp_path, '', '''
    for index in range(3):
        try:
            if index == 1:
                raise ValueError
        except ValueError:
            break
        else:
            continue
        finally:
            print(index)
    print("done")
    return 0
''')


def test_cleanup_error_overrides_break_and_finally_break_suppresses_error(tmp_path):
    assert_matches(tmp_path, '', '''
    try:
        for index in range(3):
            try:
                break
            finally:
                raise TypeError
    except TypeError:
        print("break cancelled by error")
    for index in range(3):
        try:
            raise ValueError
        finally:
            break
    print("error suppressed by break")
    try:
        raise
    except RuntimeError:
        print("no leaked active exception")
    return 0
''')


def test_float_string_and_recursive_returns_survive_cleanup_calls(tmp_path):
    assert_matches(tmp_path, '''
def mark(value: int) -> int:
    print(value)
    return value
def floating() -> float:
    try:
        return 2.5
    finally:
        mark(1)
def text() -> str:
    try:
        return "saved string"
    finally:
        mark(2)
def recursive(depth: int) -> int:
    try:
        if depth:
            return 10 + recursive(depth - 1)
        return 3
    finally:
        mark(depth)
''', '''
    print(int(floating() * 10))
    print(text())
    print(recursive(3))
    return 0
''')
