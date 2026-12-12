"""Called functions inherit the active exception, separately from return status."""
import pytest
import subprocess
import sys
import socket
import time
import urllib.request

from pyfasm import PyFasmCompiler

from test_native_exception_propagation import assert_matches


HELPERS = '''
def reraise():
    raise

def relay(depth: int):
    if depth:
        relay(depth - 1)
    else:
        reraise()
'''


@pytest.mark.parametrize('arguments', ['"outer"', '17, "outer", False, None', ''])
def test_called_reraise_retains_identity_and_payload(tmp_path, arguments):
    assert_matches(tmp_path, HELPERS, f'''
    original = ValueError({arguments})
    try:
        raise original
    except ValueError as error:
        for depth in range(4):
            try:
                relay(depth)
            except ValueError as again:
                print(again is original)
                print(again.args)
    try:
        reraise()
    except RuntimeError as error:
        print(error.args)
    return 0
''')


def test_nested_handler_restores_callers_context(tmp_path):
    assert_matches(tmp_path, HELPERS + '''
def inner():
    try:
        raise TypeError(42, "inner")
    except TypeError as local:
        try:
            reraise()
        except TypeError as again:
            print(again is local)
    reraise()
''', '''
    original = ValueError("outer")
    try:
        raise original
    except ValueError:
        try:
            inner()
        except ValueError as error:
            print(error is original)
        try:
            reraise()
        except ValueError as error:
            print(error is original)
    return 0
''')


@pytest.mark.parametrize('transfer', ['return 9', 'raise TypeError("replacement")'])
def test_function_exit_restores_active_context(tmp_path, transfer):
    assert_matches(tmp_path, HELPERS + f'''
def inner():
    try:
        raise KeyError("inner")
    except KeyError:
        {transfer}
''', '''
    original = ValueError("outer")
    try:
        raise original
    except ValueError:
        try:
            print(inner())
        except TypeError as error:
            print(error.args)
        try:
            relay(2)
        except ValueError as error:
            print(error is original)
    try:
        reraise()
    except RuntimeError as error:
        print(error.args)
    return 0
''')


def test_exceptional_finally_and_normal_finally_inherit_context(tmp_path):
    assert_matches(tmp_path, HELPERS, '''
    original = ValueError("pending")
    try:
        try:
            raise original
        finally:
            relay(2)
    except ValueError as error:
        print(error is original)
    try:
        try:
            print("normal body")
        finally:
            reraise()
    except RuntimeError as error:
        print(error.args)
    return 0
''')


@pytest.mark.parametrize('bare_in_exit', [False, True])
def test_context_exit_inherits_original_error(tmp_path, bare_in_exit):
    action = 'raise' if bare_in_exit else 'relay(2)'
    assert_matches(tmp_path, HELPERS + f'''
class Guard:
    def __enter__(self):
        return 1
    def __exit__(self, kind, value, traceback) -> bool:
        print(value is None)
        {action}
''', '''
    original = ValueError(7, "body")
    try:
        with Guard():
            raise original
    except ValueError as error:
        print(error is original)
        print(error.args)
    try:
        with Guard():
            print("normal body")
    except RuntimeError as error:
        print(error.args)
    return 0
''')


def test_normal_exit_inside_handler_retains_outer_active_error(tmp_path):
    assert_matches(tmp_path, HELPERS + '''
class Guard:
    def __enter__(self):
        return 1
    def __exit__(self, kind, value, traceback) -> bool:
        print(value is None)
        reraise()
''', '''
    original = ValueError("outer handler")
    try:
        raise original
    except ValueError:
        try:
            with Guard():
                print("normal inner body")
        except ValueError as error:
            print(error is original)
    return 0
''')


def test_generator_uses_resuming_context_not_creation_context(tmp_path):
    assert_matches(tmp_path, HELPERS + '''
def values():
    yield 1
    reraise()
''', '''
    generator = values()
    original = ValueError("resume")
    try:
        raise original
    except ValueError:
        print(next(generator))
        try:
            print(next(generator))
        except ValueError as error:
            print(error is original)
    try:
        raise KeyError("creation")
    except KeyError:
        other = values()
    print(next(other))
    try:
        print(next(other))
    except RuntimeError as error:
        print(error.args)
    return 0
''')


def test_generator_local_handler_does_not_leak_after_materialization(tmp_path):
    assert_matches(tmp_path, HELPERS + '''
def values():
    yield 1
    try:
        raise TypeError("generator local")
    except TypeError:
        try:
            reraise()
        except TypeError as error:
            print(error.args)
    reraise()
''', '''
    original = ValueError("consumer")
    try:
        raise original
    except ValueError:
        try:
            print(list(values()))
        except ValueError as error:
            print(error is original)
        try:
            reraise()
        except ValueError as error:
            print(error is original)
    return 0
''')


def test_imported_indirect_method_and_closure_calls(tmp_path):
    (tmp_path / 'context_helpers.py').write_text(HELPERS + '''
class Box:
    def invoke(self):
        reraise()

def make(marker: int):
    def closure():
        print(marker)
        reraise()
    return closure
''', encoding='utf-8')
    assert_matches(tmp_path, 'from context_helpers import reraise, Box, make\n', '''
    callback = reraise
    closure = make(9)
    box = Box()
    original = ValueError("imported")
    try:
        raise original
    except ValueError:
        try:
            callback()
        except ValueError as error:
            print(error is original)
        try:
            closure()
        except ValueError as error:
            print(error is original)
        try:
            box.invoke()
        except ValueError as error:
            print(error is original)
    return 0
''')


@pytest.mark.parametrize('transfer', ['return 7', 'break', 'continue'])
def test_control_cleanup_keeps_active_handler_until_finally(tmp_path, transfer):
    assert_matches(tmp_path, HELPERS + f'''
def inner():
    for index in range(1):
        try:
            raise TypeError("inner")
        except TypeError:
            try:
                {transfer}
            finally:
                try:
                    reraise()
                except TypeError as error:
                    print(error.args)
    return 8
''', '''
    original = ValueError("outer")
    try:
        raise original
    except ValueError:
        print(inner())
        try:
            reraise()
        except ValueError as error:
            print(error is original)
    return 0
''')


def test_generator_yield_does_not_leak_consumers_context(tmp_path):
    assert_matches(tmp_path, HELPERS + '''
def values():
    yield 1
    yield 2
    reraise()
''', '''
    generator = values()
    try:
        raise ValueError("first consumer")
    except ValueError:
        print(next(generator))
    try:
        reraise()
    except RuntimeError as error:
        print(error.args)
    print(next(generator))
    try:
        print(next(generator))
    except RuntimeError as error:
        print(error.args)
    return 0
''')


@pytest.mark.parametrize('consumer', ['map', 'filter'])
@pytest.mark.parametrize('closure', [False, True])
def test_runtime_consumer_checks_callback_errors_and_context(tmp_path, consumer, closure):
    callback = 'make(2)' if closure else 'visit'
    assert_matches(tmp_path, HELPERS + '''
def visit(value: int) -> int:
    print(value)
    if value == 2:
        reraise()
    return value

def make(stop: int):
    def visit_closure(value: int) -> int:
        print(value)
        if value == stop:
            reraise()
        return value
    return visit_closure
''', f'''
    original = ValueError(42, "callback")
    try:
        raise original
    except ValueError:
        try:
            print(list({consumer}({callback}, [1, 2, 3])))
        except ValueError as error:
            print(error is original)
            print(error.args)
    try:
        print(list({consumer}({callback}, [1, 2, 3])))
    except RuntimeError as error:
        print(error.args)
    return 0
''')


@pytest.mark.skipif(sys.platform != 'win32', reason='Native thread isolation')
def test_active_context_is_private_to_each_native_thread(tmp_path):
    entry = tmp_path / 'main.py'
    entry.write_text(HELPERS + '''
def worker(counter: int) -> int:
    try:
        reraise()
    except RuntimeError:
        atomic_add(counter, 1)
    for index in range(50):
        original = TypeError(index, "thread")
        try:
            raise original
        except TypeError:
            try:
                relay(3)
            except TypeError as error:
                if error is original:
                    atomic_add(counter, 1)
    return 0

def main():
    shared = alloc_memory(64)
    shared[0] = 0
    original = ValueError("main thread")
    try:
        raise original
    except ValueError:
        first = spawn_thread(worker, shared)
        second = spawn_thread(worker, shared)
        third = spawn_thread(worker, shared)
        fourth = spawn_thread(worker, shared)
        wait_thread(first)
        wait_thread(second)
        wait_thread(third)
        wait_thread(fourth)
        try:
            reraise()
        except ValueError as error:
            print(error is original)
    print(shared[0])
    free_memory(shared)
    return 0
''', encoding='utf-8')
    ok, binary, log = PyFasmCompiler().compile_file(str(entry), strict=True)
    assert ok, log
    actual = subprocess.run([binary], capture_output=True, text=True, timeout=15)
    assert actual.returncode == 0, actual.stderr
    assert actual.stdout == 'True\n204\n'
    assert actual.stderr == ''


@pytest.mark.skipif(sys.platform != 'win32', reason='Native callback boundaries')
@pytest.mark.parametrize('boundary', ['thread', 'gui'])
def test_foreign_callback_error_is_reported_at_boundary(tmp_path, boundary):
    entry = tmp_path / 'main.py'
    source = '''
def fail(value: int) -> int:
    raise ValueError(42, "callback failed")
'''
    if boundary == 'thread':
        source += '''
def main():
    thread = spawn_thread(fail, 9)
    wait_thread(thread)
    print("wrong success")
    return 0
'''
    else:
        source = 'import tkinter as tk\n' + source + '''
def main():
    root = tk.Tk()
    root.after(20, fail)
    root.mainloop()
    print("wrong success")
    return 0
'''
    entry.write_text(source, encoding='utf-8')
    ok, binary, log = PyFasmCompiler().compile_file(str(entry), strict=True, gui=False)
    assert ok, log
    actual = subprocess.run([binary], capture_output=True, text=True, timeout=15)
    assert actual.returncode == 1, actual
    assert actual.stdout == ''
    assert actual.stderr == 'PyFASM native runtime error: ValueError: (42, \'callback failed\')\n'


@pytest.mark.skipif(sys.platform != 'win32', reason='Native HTTP boundary')
def test_http_handler_error_stops_before_serializing_result(tmp_path):
    with socket.socket() as listener:
        listener.bind(('127.0.0.1', 0))
        port = listener.getsockname()[1]
    entry = tmp_path / 'main.py'
    entry.write_text(f'''
from fastapi import FastAPI
import uvicorn
app = FastAPI()

@app.get("/fail")
def fail() -> int:
    raise ValueError(42, "http failed")

if __name__ == "__main__":
    uvicorn.run(app, host="127.0.0.1", port={port})
''', encoding='utf-8')
    ok, binary, log = PyFasmCompiler().compile_file(str(entry), strict=True, gui=False)
    assert ok, log
    process = subprocess.Popen([binary], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            try:
                urllib.request.urlopen(f'http://127.0.0.1:{port}/fail', timeout=1).close()
            except OSError:
                if process.poll() is not None:
                    break
                time.sleep(0.05)
            else:
                pytest.fail('Handler failure produced a successful HTTP response')
        stdout, stderr = process.communicate(timeout=3)
        assert process.returncode == 1, (stdout, stderr)
        assert b"PyFASM native runtime error: ValueError: (42, 'http failed')\n" in stderr
    finally:
        if process.poll() is None:
            process.kill()
            process.communicate()


@pytest.mark.parametrize('count', [0, 1, 2, 3, 4, 6])
def test_constructor_scratch_does_not_overwrite_inherited_context(tmp_path, count):
    parameters = ', '.join(f'arg{index}: int' for index in range(count))
    signature = 'self' + (', ' + parameters if parameters else '')
    arguments = ', '.join(str(index) for index in range(count))
    assert_matches(tmp_path, HELPERS + f'''
class Box:
    def __init__({signature}):
        self.value = 7
''', f'''
    original = ValueError("constructor caller")
    try:
        raise original
    except ValueError:
        box = Box({arguments})
        print(box.value)
        try:
            reraise()
        except ValueError as error:
            print(error is original)
    return 0
''')
