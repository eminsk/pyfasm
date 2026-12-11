"""Native user calls preserve observable Python argument evaluation order."""
import subprocess
import sys

from pyfasm import PyFasmCompiler


def test_calls_evaluate_receiver_then_arguments_in_source_order(tmp_path):
    entry = tmp_path / 'main.py'
    entry.write_text('''
trace = 0
def mark(value: int) -> int:
    global trace
    trace = trace * 10 + value
    return value
def pair(a: int, b: int) -> int:
    return a * 10 + b
def six(a: int, b: int, c: int, d: int, e: int, f: int) -> int:
    return a + b + c + d + e + f
def floating(a: float, b: float) -> float:
    return a * 10 + b
class Calculator:
    def pair(self, a: int, b: int) -> int:
        return a * 10 + b
def receiver() -> Calculator:
    mark(1)
    return Calculator()
def make(offset: int):
    def add(a: int, b: int) -> int:
        return offset + a * 10 + b
    return add
def first(a: int) -> int:
    return a + 100
def second(a: int) -> int:
    return a + 200
def six_indirect(a: int, b: int, c: int, d: int, e: int, f: int) -> int:
    return a + b + c + d + e + f
def nothing() -> int:
    return 7
def five(a: int, b: int, c: int, d: int, e: int) -> int:
    return a + b + c + d + e
def seven(a: int, b: int, c: int, d: int, e: int, f: int, g: int) -> int:
    return a + b + c + d + e + f + g
def make_many(offset: int):
    def add(a: int, b: int, c: int, d: int, e: int, f: int) -> int:
        return offset + a + b + c + d + e + f
    return add
selected = first
def change_selected() -> int:
    global selected
    selected = second
    return 3
def main():
    global trace
    print(pair(mark(1), mark(2)))
    print(trace)
    trace = 0
    print(pair(b=mark(1), a=mark(2)))
    print(trace)
    trace = 0
    print(six(mark(1), mark(2), mark(3), mark(4), mark(5), mark(6)))
    print(trace)
    trace = 0
    print(six(f=mark(1), e=mark(2), d=mark(3), c=mark(4), b=mark(5), a=mark(6)))
    print(trace)
    trace = 0
    print(int(floating(b=mark(1), a=mark(2))))
    print(trace)
    trace = 0
    print(receiver().pair(b=mark(2), a=mark(3)))
    print(trace)
    trace = 0
    print(pair(*(mark(1), mark(2))))
    print(trace)
    trace = 0
    closure = make(5)
    print(closure(mark(1), mark(2)))
    print(trace)
    print(selected(change_selected()))
    print(selected(3))
    trace = 0
    indirect = six_indirect
    print(indirect(mark(1), mark(2), mark(3), mark(4), mark(5), mark(6)))
    print(trace)
    zero = nothing
    print(zero())
    trace = 0
    print(pair(pair(mark(1), mark(2)), pair(mark(3), mark(4))))
    print(trace)
    print(five(1, 2, 3, 4, 5))
    indirect_five = five
    print(indirect_five(1, 2, 3, 4, 5))
    print(seven(1, 2, 3, 4, 5, 6, 7))
    indirect_seven = seven
    print(indirect_seven(1, 2, 3, 4, 5, 6, 7))
    many = make_many(100)
    print(many(1, 2, 3, 4, 5, 6))
    return 0
if __name__ == '__main__':
    main()
''', encoding='utf-8')
    expected = subprocess.run([sys.executable, str(entry)], capture_output=True, text=True, check=True)
    ok, binary, log = PyFasmCompiler().compile_file(str(entry), strict=True, keep_asm=True)
    assert ok, log
    actual = subprocess.run([binary], capture_output=True, text=True, timeout=15)
    assert actual.returncode == expected.returncode, actual
    assert actual.stdout == expected.stdout
