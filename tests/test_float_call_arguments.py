import subprocess

from pyfasm import PyFasmCompiler


def test_numeric_arguments_use_float_parameter_representation(tmp_path):
    entry = tmp_path / 'main.py'
    entry.write_text('''
from typing import Tuple
visits = 0
def next_value() -> int:
    global visits
    visits += 1
    return 8
def affine(value: float, offset: float = 2) -> float:
    return value * 0.5 + offset
def blend(a: float, b: float, t: float) -> float:
    return a + (b - a) * t
def six(a: float, b: float, c: float, d: float, e: float, f: float) -> float:
    return a + b + c + d + e + f
class Calculator:
    def scale(self, value: float, factor: float = 3) -> float:
        return value * factor
def main():
    colors = (20, 100)
    print(int(blend(colors[0], colors[1], 0.25)))
    print(int(affine(-4)))
    print(int(affine(offset=5, value=6)))
    print(int(affine(True, False)))
    print(int(six(1, 2, 3, 4, 5, 6)))
    calc = Calculator()
    print(int(calc.scale(4)))
    print(int(calc.scale(factor=2, value=-3)))
    print(int(affine(next_value())), visits)
    return 0
''')
    ok, binary, log = PyFasmCompiler().compile_file(str(entry), strict=True, keep_asm=False)
    assert ok, log
    result = subprocess.run([binary], capture_output=True, text=True, timeout=15)
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == ['40', '0', '8', '0', '21', '12', '-6', '6 1']
