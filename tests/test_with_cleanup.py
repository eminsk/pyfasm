"""Resource ownership and context cleanup on all implemented native exits."""
import ctypes
from ctypes import wintypes
import subprocess
import queue
import threading

import pytest

from pyfasm import PyFasmCompiler
from test_native_exception_propagation import assert_matches


MANAGERS = '''
class Guard:
    def __init__(self, number: int, suppress: bool = False):
        self.number = number
        self.suppress = suppress
    def __enter__(self) -> int:
        print(self.number)
        return self.number + 10
    def __exit__(self, exc_type, exc_value, traceback) -> bool:
        print(self.number + 100)
        return self.suppress
class NoReturn:
    def __enter__(self) -> int:
        print(1)
        return 9
    def __exit__(self, a, b, c):
        print(2)
class BadEntry:
    def __enter__(self) -> int:
        print(3)
        raise ValueError
    def __exit__(self, a, b, c) -> bool:
        print("wrong failed entry exit")
        return False
class BadExit:
    def __enter__(self) -> int:
        return 5
    def __exit__(self, a, b, c) -> bool:
        print("exit replaced error")
        raise TypeError
'''


def test_multiple_managers_return_and_rebinding(tmp_path):
    assert_matches(tmp_path, MANAGERS + '''
def run() -> int:
    with Guard(1) as first, Guard(2) as second:
        first = 999
        return second
''', '''
    print(run())
    return 0
''')


def test_suppression_and_exception_replacement(tmp_path):
    assert_matches(tmp_path, MANAGERS, '''
    try:
        with Guard(1), Guard(2, True):
            raise ValueError
    except ValueError:
        print("wrong unsuppressed")
    with Guard(3, True):
        with BadExit():
            raise ValueError
    try:
        with BadExit():
            raise ValueError
    except TypeError:
        print("caught exit error")
    try:
        with NoReturn():
            raise ValueError
    except ValueError:
        print("implicit None does not suppress")
    return 0
''')


def test_failed_entry_only_exits_successfully_entered_managers(tmp_path):
    assert_matches(tmp_path, MANAGERS, '''
    try:
        with Guard(1), BadEntry():
            print("wrong body")
    except ValueError:
        print("caught entry error")
    return 0
''')


def test_return_break_continue_and_finally_order(tmp_path):
    assert_matches(tmp_path, MANAGERS, '''
    for index in range(3):
        with Guard(index):
            try:
                if index == 0:
                    continue
                break
            finally:
                print(index + 20)
    else:
        print("wrong else")
    try:
        with Guard(7):
            try:
                raise ValueError
            finally:
                print("inner finally")
    except ValueError:
        print("outer caught")
    finally:
        print("outer finally")
    return 0
''')


def test_truthy_and_falsy_container_exit_results(tmp_path):
    assert_matches(tmp_path, '''
class Suppress:
    def __enter__(self) -> int:
        return 0
    def __exit__(self, a, b, c) -> list[int]:
        return [1]
class Propagate:
    def __enter__(self) -> int:
        return 0
    def __exit__(self, a, b, c) -> list[int]:
        return []
''', '''
    with Suppress():
        raise ValueError
    try:
        with Propagate():
            raise ValueError
    except ValueError:
        print("caught empty exit result")
    print("done")
    return 0
''')


def test_exit_truthiness_error_replaces_pending_error(tmp_path):
    assert_matches(tmp_path, '''
class BadTruth:
    def __bool__(self) -> bool:
        raise TypeError
class Guard:
    def __enter__(self) -> int:
        return 1
    def __exit__(self, a, b, c) -> BadTruth:
        return BadTruth()
''', '''
    try:
        with Guard():
            raise ValueError
    except TypeError:
        print("truthiness replaced pending error")
    with Guard():
        print("normal exit ignores exit truthiness")
    return 0
''')


def test_error_assigning_enter_value_still_exits_manager(tmp_path):
    assert_matches(tmp_path, MANAGERS + '''
class Target:
    @property
    def value(self) -> int:
        return 0
    @value.setter
    def value(self, value: int):
        raise TypeError
''', '''
    target = Target()
    try:
        with Guard(4) as target.value:
            print("wrong body after assignment error")
    except TypeError:
        print("assignment error caught")
    return 0
''')


def test_normal_exit_error_cannot_be_caught_by_its_own_body_handler(tmp_path):
    assert_matches(tmp_path, MANAGERS, '''
    try:
        with BadExit():
            try:
                print("body completed")
            except TypeError:
                print("wrong body handler")
    except TypeError:
        print("caught outside context")
    return 0
''')


def test_attribute_and_subscript_as_targets(tmp_path):
    assert_matches(tmp_path, MANAGERS + '''
class Target:
    def __init__(self):
        self.value = 0
''', '''
    target = Target()
    values = [0, 0]
    with Guard(1) as target.value, Guard(2) as values[1]:
        print(target.value)
        print(values[1])
    for target.value in [4, 5]:
        print(target.value)
    for values[0] in [6, 7]:
        print(values[0])
    return 0
''')


@pytest.mark.parametrize('method', [
    'def __enter__(self):\n        return 1',
    'def __exit__(self, a, b, c):\n        return False',
    'def __enter__(self):\n        return 1\n    def __exit__(self, a, b, c):\n        return c is not None',
])
@pytest.mark.parametrize('strict', [False, True])
def test_incomplete_or_exception_inspecting_protocol_rejected(tmp_path, method, strict):
    entry = tmp_path / 'main.py'
    entry.write_text('class Guard:\n    ' + method + '\ndef main():\n    with Guard():\n        pass\n', encoding='utf-8')
    ok, report = PyFasmCompiler().check_file(str(entry), strict=strict)
    assert not ok
    assert any(d.code == 'E3005' for d in report.errors)


def test_file_handles_closed_before_return_error_and_rebinding(tmp_path):
    # CreateFileA denies a second writer while the first handle remains open.
    # Check from the parent before the child exits, so process teardown cannot
    # conceal leaked handles.
    files = [tmp_path / f'file{index}.txt' for index in range(4)]
    entry = tmp_path / 'main.py'
    entry.write_text(f'''
def returned() -> int:
    with open({str(files[0])!r}, "w") as handle:
        handle.write("return")
        handle = 0
        return 17
def failed():
    with open({str(files[1])!r}, "w"):
        raise ValueError
def main():
    print(returned())
    try:
        failed()
    except ValueError:
        print("caught")
    for index in range(2):
        with open({str(files[2])!r}, "w"):
            break
    for index in range(2):
        with open({str(files[3])!r}, "w"):
            continue
    input("READY")
    return 0
if __name__ == '__main__':
    main()
''', encoding='utf-8')
    ok, binary, log = PyFasmCompiler().compile_file(str(entry), strict=True)
    assert ok, log
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                                  wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    kernel.CreateFileW.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    process = subprocess.Popen([binary], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        ready = queue.Queue()
        def read_until_ready():
            output = bytearray()
            while not output.endswith(b'READY'):
                byte = process.stdout.read(1)
                if not byte:
                    break
                output.extend(byte)
            ready.put(bytes(output))
        reader = threading.Thread(target=read_until_ready, daemon=True)
        reader.start()
        output = ready.get(timeout=10)
        assert output.endswith(b'READY'), output
        reader.join(timeout=1)
        for path in files:
            handle = kernel.CreateFileW(str(path), 0x40000000, 0, None, 3, 0x80, None)
            assert handle != ctypes.c_void_p(-1).value, (path, ctypes.get_last_error())
            kernel.CloseHandle(handle)
        _, stderr = process.communicate(b'\n', timeout=10)
        assert process.returncode == 0, stderr
        assert files[0].read_text() == 'return'
    finally:
        if process.poll() is None:
            process.kill()
            process.communicate()


def test_missing_file_is_catchable_before_entering_body(tmp_path):
    path = tmp_path / 'absent' / 'missing.txt'
    assert_matches(tmp_path, MANAGERS, f'''
    try:
        with Guard(1), open({str(path)!r}) as handle:
            print("wrong missing file body")
    except FileNotFoundError:
        print("missing file")
    return 0
''')
