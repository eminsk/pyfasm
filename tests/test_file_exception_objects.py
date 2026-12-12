"""File failures retain Python-compatible scalar fields across native cleanup."""
import ctypes
import subprocess
import sys
import pytest

from pyfasm import PyFasmCompiler
from test_native_exception_propagation import assert_matches
from test_exception_messages import assert_failure

pytestmark = pytest.mark.skipif(sys.platform != 'win32', reason='Differential Windows OSError semantics')


@pytest.mark.parametrize('kind', ['OSError', 'FileNotFoundError', 'PermissionError'])
@pytest.mark.parametrize('arguments', ['','"detail"', '2, "missing"',
                                     '2, "missing", "file.txt"', '13, "denied", None',
                                     '1, "denied", "quotes \' and \\""'])
def test_explicit_os_error_fields_and_text(tmp_path, kind, arguments):
    assert_matches(tmp_path, '', f'''
    original = {kind}({arguments})
    try:
        raise original
    except OSError as error:
        print(error is original)
        print(error.args)
        print(str(error))
        print(repr(error))
        print(error.errno)
        print(error.strerror)
        print(error.filename)
        print(error.winerror)
        print(error.filename2)
        print(error.errno == 2)
        print(error.filename is None)
        print(isinstance(error, FileNotFoundError))
        print(isinstance(error, PermissionError))
    return 0
''')


@pytest.mark.parametrize('nested', [False, True])
def test_missing_open_object_matches_cpython(tmp_path, nested):
    missing = tmp_path / 'absent' / 'file.txt' if nested else tmp_path / 'missing.txt'
    assert_matches(tmp_path, '', f'''
    try:
        with open({str(missing)!r}) as handle:
            print("wrong body")
    except OSError as error:
        print(error.args)
        print(str(error))
        print(repr(error))
        print(error.errno)
        print(error.strerror)
        print(error.filename)
        print(error.winerror)
        print(error.filename2)
        print(isinstance(error, FileNotFoundError))
        saved = error
        try:
            raise
        except FileNotFoundError as again:
            print(again is saved)
    print(saved.filename)
    return 0
''')


def test_file_error_crosses_recursion_generator_and_context(tmp_path):
    missing = tmp_path / 'missing.txt'
    assert_matches(tmp_path, f'''
class Guard:
    def __enter__(self):
        print("enter")
        return 1
    def __exit__(self, kind, value, traceback) -> bool:
        print(kind is FileNotFoundError)
        print(value.filename)
        print(value.errno == 2)
        return False

def fail(depth: int):
    if depth:
        try:
            fail(depth - 1)
        finally:
            print(depth)
    else:
        with Guard():
            open({str(missing)!r})

def broken():
    yield 1
    fail(3)
''', '''
    try:
        print(list(broken()))
    except FileNotFoundError as error:
        print(error.args)
        print(error.filename)
        print(repr(error))
    return 0
''')


def test_constructor_argument_order_and_field_aliases(tmp_path):
    assert_matches(tmp_path, '''
def number() -> int:
    print("errno")
    return 13
def message() -> str:
    print("strerror")
    return "denied"
def filename() -> str:
    print("filename")
    return "path"
''', '''
    error = PermissionError(number(), message(), filename())
    number_alias = error.errno
    filename_alias = error.filename
    print(number_alias == 13)
    print(filename_alias == "path")
    other = ValueError(number_alias, filename_alias)
    print(other.args)
    print(error.args)
    return 0
''')


@pytest.mark.parametrize('filename', ['данные_日本語.txt', "quotes ' file.txt"])
def test_unicode_paths_success_and_missing_error(tmp_path, filename):
    path = tmp_path / filename
    assert_matches(tmp_path, '', f'''
    with open({str(path)!r}, "w") as handle:
        handle.write("native data")
    with open({str(path)!r}, "r") as handle:
        print(handle.read())
    try:
        open({str(path) + '.missing'!r})
    except FileNotFoundError as error:
        print(error.filename)
        print(str(error))
        print(repr(error))
    return 0
''')
    assert path.read_text(encoding='utf-8') == 'native data'


def test_directory_open_permission_error(tmp_path):
    assert_matches(tmp_path, '', f'''
    try:
        open({str(tmp_path)!r})
    except PermissionError as error:
        print(error.args)
        print(error.errno)
        print(error.filename)
        print(error.winerror)
        print(str(error))
        print(repr(error))
    return 0
''')


def test_filename_evaluated_once_and_outer_exit_can_suppress(tmp_path):
    missing = tmp_path / 'missing.txt'
    assert_matches(tmp_path, f'''
class Guard:
    def __enter__(self):
        return 1
    def __exit__(self, kind, value, traceback) -> bool:
        print(value.args)
        print(value.filename)
        return value.errno == 2

def filename() -> str:
    print("filename evaluated")
    return {str(missing)!r}
''', '''
    with Guard():
        with open(filename()) as handle:
            print("wrong body")
    print("suppressed")
    return 0
''')


@pytest.mark.skipif(sys.platform != 'win32', reason='Windows sharing violation')
def test_exclusive_file_lock_maps_to_permission_error(tmp_path):
    from ctypes import wintypes
    path = tmp_path / 'locked.txt'
    path.write_text('locked', encoding='utf-8')
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                                  wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    kernel.CreateFileW.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    handle = kernel.CreateFileW(str(path), 0x80000000, 0, None, 3, 0x80, None)
    assert handle != ctypes.c_void_p(-1).value
    try:
        assert_matches(tmp_path, '', f'''
    try:
        open({str(path)!r})
    except PermissionError as error:
        print(error.args)
        print(error.filename)
        print(error.winerror)
        print(str(error))
    return 0
''')
    finally:
        kernel.CloseHandle(handle)


@pytest.mark.parametrize('gui_runtime', [False, True])
def test_file_objects_in_both_runtime_variants(tmp_path, gui_runtime):
    path = tmp_path / 'данные.txt'
    entry = tmp_path / 'main.py'
    entry.write_text(('import tkinter\n' if gui_runtime else '') + f'''
def main():
    with open({str(path)!r}, "w") as handle:
        handle.write("saved")
    try:
        open({str(path) + '.missing'!r})
    except FileNotFoundError as error:
        print(error.errno)
        print(error.filename)
    return 0
''', encoding='utf-8')
    ok, binary, log = PyFasmCompiler().compile_file(str(entry), strict=True, gui=False)
    assert ok, log
    actual = subprocess.run([binary], capture_output=True, text=True, timeout=10)
    assert actual.returncode == 0, actual.stderr
    assert actual.stdout == f'2\n{path}.missing\n'
    assert actual.stderr == ''
    assert path.read_text(encoding='utf-8') == 'saved'


@pytest.mark.parametrize('field', ['errno', 'strerror', 'filename', 'winerror', 'filename2'])
def test_os_field_on_another_builtin_raises_attribute_error(tmp_path, field):
    assert_matches(tmp_path, '', f'''
    original = ValueError("original")
    try:
        print(original.{field})
    except AttributeError as error:
        print(error.args)
    return 0
''')


def test_terminal_file_error_text(tmp_path):
    assert_failure(tmp_path, '', '    raise FileNotFoundError(2, "missing", "file.txt")\n',
                   'FileNotFoundError', "[Errno 2] missing: 'file.txt'")


def test_terminal_open_error_uses_original_filename(tmp_path):
    path = str(tmp_path / 'absent.txt')
    assert_failure(tmp_path, '', f'    open({path!r})\n',
                   'FileNotFoundError', f'[Errno 2] No such file or directory: {path!r}')


def test_unknown_windows_mapping_fails_explicitly(tmp_path):
    entry = tmp_path / 'main.py'
    invalid = str(tmp_path / 'invalid|name.txt')
    entry.write_text(f'''def main():
    try:
        open({invalid!r})
    except OSError as error:
        print("wrong fabricated error object")
    return 0
''', encoding='utf-8')
    ok, binary, log = PyFasmCompiler().compile_file(str(entry), strict=True)
    assert ok, log
    actual = subprocess.run([binary], capture_output=True, text=True, timeout=10)
    assert actual.returncode == 1
    assert actual.stdout == ''
    assert 'unsupported native open error: Windows error mapping is not implemented' in actual.stderr


@pytest.mark.parametrize('expression', [
    'OSError(17, "exists")', 'OSError(number, "dynamic")',
    'FileNotFoundError(2, "missing", "file", 5)',
    'PermissionError(13, "denied", "source", None, "dest")',
    'OSError(None, "missing")', 'OSError(2, 12)',
    'open("file", "rb")', 'open("file", "r+")',
    'open("file", encoding="utf-8")', 'open(12)',
])
@pytest.mark.parametrize('strict', [False, True])
def test_unsupported_file_semantics_are_diagnosed(tmp_path, expression, strict):
    entry = tmp_path / 'main.py'
    entry.write_text(f'def main():\n    number = 2\n    print({expression})\n', encoding='utf-8')
    ok, report = PyFasmCompiler().check_file(str(entry), strict=strict)
    assert not ok
    assert any(d.code == 'E3005' for d in report.errors)
