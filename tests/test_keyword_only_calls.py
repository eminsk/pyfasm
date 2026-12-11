"""Keyword-only binding uses the same native ABI after Python binding."""
import subprocess
import sys

import pytest

from pyfasm import PyFasmCompiler


@pytest.mark.parametrize('imported', [False, True])
def test_keyword_only_functions_methods_and_defaults(tmp_path, imported):
    definitions = '''
events = 0
def mark(value: int) -> int:
    global events
    events = events * 10 + value
    return value
def get_events() -> int:
    return events
def f(a: int, /, b: int = 2, *, c: int, d: int = mark(1)) -> int:
    return a * 1000 + b * 100 + c * 10 + d
def append(*, items: list[int] = []) -> int:
    items.append(1)
    return len(items)
def many(a: int, *, b: int, c: int, d: int, e: int, f: int) -> int:
    return a + b * 10 + c * 100 + d * 1000 + e * 10000 + f * 100000
def floating(*, value: float = 2) -> float:
    return value + 0.5
class Base:
    def __init__(self, *, value: int = 8):
        self.value = value
    def method(self, a: int = 3, *, b: int) -> int:
        return self.value + a * 10 + b
    @staticmethod
    def static(*, value: int = 9) -> int:
        return value
    @classmethod
    def class_method(cls, *, value: int = 12) -> int:
        return value
class Child(Base):
    pass
'''
    calls = '''
def main():
    print(f(2, c=3))
    print(f(2, d=mark(4), c=mark(5), b=mark(6)))
    print(mark(7))
    print(get_events())
    print(append())
    print(append())
    print(append(items=[]))
    print(many(1, f=6, e=5, d=4, c=3, b=2))
    print(int(floating() * 10))
    print(int(floating(value=3) * 10))
    instance = Child(value=11)
    print(instance.method(b=4))
    print(Child().method(5, b=6))
    print(Base.static())
    print(Base.static(value=10))
    print(Child.class_method())
    print(Base.class_method(value=13))
    return 0
if __name__ == '__main__':
    main()
'''
    entry = tmp_path / 'main.py'
    if imported:
        (tmp_path / 'library.py').write_text(definitions, encoding='utf-8')
        definitions = 'from library import f, append, many, floating, Base, Child, mark, get_events\n'
    entry.write_text(definitions + calls, encoding='utf-8')
    expected = subprocess.run([sys.executable, str(entry)], capture_output=True, text=True, check=True)
    ok, binary, log = PyFasmCompiler().compile_file(str(entry), strict=True)
    assert ok, log
    actual = subprocess.run([binary], capture_output=True, text=True, timeout=15)
    assert actual.returncode == expected.returncode, actual
    assert actual.stdout == expected.stdout


@pytest.mark.parametrize('call', ['Example(2)', 'Example(typo=2)', 'Example()'])
def test_constructor_keyword_only_errors(tmp_path, call):
    entry = tmp_path / 'main.py'
    entry.write_text('class Example:\n    def __init__(self, *, value: int):\n        self.value = value\n'
                     'def main():\n    instance = ' + call + '\n', encoding='utf-8')
    ok, report = PyFasmCompiler().check_file(str(entry))
    assert not ok
    assert any(d.code == 'E3004' for d in report.errors)
