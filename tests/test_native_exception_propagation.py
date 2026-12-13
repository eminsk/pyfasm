"""Generated-call exception status must cross native frames without side effects."""
import subprocess
import sys

import pytest

from pyfasm import PyFasmCompiler


def assert_matches(tmp_path, definitions, main, imported=False):
    entry = tmp_path / 'main.py'
    if imported:
        (tmp_path / 'library.py').write_text(definitions, encoding='utf-8')
        names = 'fail, relay, succeed, Box, make'
        definitions = f'from library import {names}\n'
    entry.write_text(definitions + '\ndef main():\n' + main +
                     "\nif __name__ == '__main__':\n    main()\n", encoding='utf-8')
    expected = subprocess.run([sys.executable, str(entry)], capture_output=True, text=True, check=True, timeout=10)
    ok, binary, log = PyFasmCompiler().compile_file(str(entry), strict=True)
    assert ok, log
    actual = subprocess.run([binary], capture_output=True, text=True, timeout=10)
    assert actual.returncode == expected.returncode, actual
    assert actual.stdout == expected.stdout
    assert actual.stderr == ''


DEFINITIONS = '''
def fail(zero: int) -> int:
    return 25 // zero
def relay(depth: int, zero: int) -> int:
    if depth:
        return 100 + relay(depth - 1, zero)
    return fail(zero)
def succeed(a: int, b: int, c: int, d: int, e: int, f: int) -> int:
    return a + b + c + d + e + f
class Box:
    def __init__(self, zero: int):
        self.value = fail(zero)
    def method(self, zero: int) -> int:
        return fail(zero)
    def __call__(self, zero: int) -> int:
        return fail(zero)
def make(offset: int):
    def closure(a: int, b: int, c: int, d: int, e: int, f: int) -> int:
        return offset + a + b + c + d + e // f
    return closure
'''


@pytest.mark.parametrize('imported', [False, True])
def test_calls_recursion_methods_constructor_and_indirect(tmp_path, imported):
    assert_matches(tmp_path, DEFINITIONS, '''
    total = 0
    box = Box(1)
    callback = fail
    closure = make(9)
    for index in range(20):
        try:
            print(1 + relay(4, 0))
        except:
            total += 1
        try:
            print(succeed(1, 2, 3, 4, 5, fail(0)))
        except:
            total += 2
        try:
            bad = Box(0)
        except:
            total += 3
        try:
            print(box.method(0))
        except:
            total += 4
        try:
            print(box(0))
        except:
            total += 5
        try:
            print(callback(0))
        except:
            total += 6
        try:
            print(closure(1, 2, 3, 4, 5, 0))
        except:
            total += 7
        try:
            print(succeed(1, 2, 3, 4, 5, 6))
        except:
            print("stale error status")
    print(total)
    print(box.value)
    return 0
''', imported)


def test_handled_helper_error_and_protocol_calls(tmp_path):
    assert_matches(tmp_path, '''
def handled() -> int:
    try:
        assert False
    except:
        return 17
class Empty:
    def __len__(self) -> int:
        assert False
        return 1
class BadBool:
    def __bool__(self) -> bool:
        assert False
        return True
class GoodBool:
    def __bool__(self) -> bool:
        return True
''', '''
    print(handled())
    try:
        if Empty():
            print("unreachable len")
    except:
        print("caught len")
    try:
        assert BadBool()
    except:
        print("caught bool")
    assert GoodBool()
    print("done")
    return 0
''')


def test_invalid_indirect_call_is_catchable(tmp_path):
    assert_matches(tmp_path, '', '''
    callback = 0
    try:
        callback(1)
        print("unreachable")
    except:
        print("caught invalid callable")
    return 0
    ''')


def test_imported_function_values_keep_their_module_identity(tmp_path):
    """Two imported ``f`` symbols must remain distinct when passed as values."""
    files = {
        "main.py": (
            "import a, c\n"
            "print(a.g(), c.g())\n"
        ),
        "a.py": (
            "from b import f as x\n"
            "def apply(fn):\n"
            "    return fn()\n"
            "def g():\n"
            "    return apply(x)\n"
        ),
        "b.py": (
            "def f():\n"
            "    return 11\n"
        ),
        "c.py": (
            "from d import f as x\n"
            "def apply(fn):\n"
            "    return fn()\n"
            "def g():\n"
            "    return apply(x)\n"
        ),
        "d.py": (
            "def f():\n"
            "    return 22\n"
        ),
    }
    for relative, source in files.items():
        (tmp_path / relative).write_text(source, encoding="utf-8")

    expected = subprocess.run(
        [sys.executable, str(tmp_path / "main.py")],
        capture_output=True,
        text=True,
        timeout=10,
    )
    ok, binary, log = PyFasmCompiler().compile_file(
        str(tmp_path / "main.py"),
        strict=True,
    )
    assert ok, log
    actual = subprocess.run(
        [binary],
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert actual.returncode == expected.returncode
    assert actual.stdout == expected.stdout
    assert actual.stderr == expected.stderr == ""
