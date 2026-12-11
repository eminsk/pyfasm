"""Nonconstant defaults are evaluated at definition time and retain identity."""
import subprocess
import sys

from pyfasm import PyFasmCompiler


def assert_matches_cpython(entry):
    expected = subprocess.run([sys.executable, str(entry)], capture_output=True, text=True, check=True)
    ok, binary, log = PyFasmCompiler().compile_file(str(entry), strict=True, keep_asm=True)
    assert ok, log
    actual = subprocess.run([binary], capture_output=True, text=True, timeout=15)
    assert actual.returncode == expected.returncode, actual
    assert actual.stdout == expected.stdout


def test_module_function_defaults_match_cpython(tmp_path):
    entry = tmp_path / 'main.py'
    entry.write_text('''
events = 0
def mark(value: int) -> int:
    global events
    events = events * 10 + value
    return value
value = 10
def capture(number: int = value) -> int:
    return number
value = 90
def append(value: int, items: list[int] = []) -> int:
    items.append(value)
    return len(items)
def created(number: int = mark(1)) -> int:
    return number
def unused(number: int = mark(2)) -> int:
    return number
def two(a: int = mark(3), b: int = mark(4)) -> int:
    return a * 10 + b
def main():
    print(events)
    print(capture())
    print(append(1))
    print(append(2))
    print(append(3, []))
    print(append(4))
    print(created())
    print(created())
    print(two())
    print(events)
    return 0
if __name__ == '__main__':
    main()
''', encoding='utf-8')
    assert_matches_cpython(entry)


def test_method_constructor_and_inherited_defaults_match_cpython(tmp_path):
    entry = tmp_path / 'main.py'
    entry.write_text('''
events = 0
def mark(value: int) -> int:
    global events
    events = events * 10 + value
    return value
class Base:
    label = mark(1)
    def __init__(self, items: list[int] = []):
        self.items = items
    def add(self, value: int, items: list[int] = []) -> int:
        items.append(value)
        return len(items)
    @staticmethod
    def number(value: int = mark(2)) -> int:
        return value
class Child(Base):
    pass
def main():
    print(events)
    first = Base()
    second = Child()
    first.items.append(7)
    print(len(second.items))
    print(first.add(1))
    print(second.add(2))
    print(Base.number())
    print(Child.number())
    print(events)
    return 0
if __name__ == '__main__':
    main()
''', encoding='utf-8')
    assert_matches_cpython(entry)


def test_imported_defaults_and_top_level_execution_match_cpython(tmp_path):
    (tmp_path / 'library.py').write_text('''
value = 12
def capture(number: int = value) -> int:
    return number
value = 90
def append(value: int, items: list[int] = []) -> int:
    items.append(value)
    return len(items)
''', encoding='utf-8')
    entry = tmp_path / 'main.py'
    entry.write_text('''
from library import capture, append
print(capture())
print(append(1))
print(append(2))
''', encoding='utf-8')
    assert_matches_cpython(entry)


def test_default_retains_callable_and_lambda_definition_value(tmp_path):
    entry = tmp_path / 'main.py'
    entry.write_text('''
value = 4
captured = lambda number=value: number
value = 40
def first(number: int) -> int:
    return number + 1
def second(number: int) -> int:
    return number + 100
chosen = first
def apply(number: int, function=chosen) -> int:
    return function(number)
chosen = second
def main():
    print(captured())
    print(apply(3))
    print(apply(3, second))
    print(apply(3))
    return 0
if __name__ == '__main__':
    main()
''', encoding='utf-8')
    assert_matches_cpython(entry)
