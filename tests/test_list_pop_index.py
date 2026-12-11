import subprocess

from pyfasm import PyFasmCompiler


def test_pop_index_preserves_order_and_nested_receiver(tmp_path):
    source = '''
def main():
    values = [10, 20, 30, 40, 50]
    a = values.pop(1)
    b = values.pop(-2)
    c = values.pop(0)
    d = values.pop()
    print(a, b, c, d, len(values), values[0])
    nested = [[1, 2, 3], [4, 5, 6]]
    value = nested[1].pop(0)
    print(value, len(nested[1]), nested[1][0], nested[1][1])
    return 0
'''
    entry = tmp_path / 'main.py'
    entry.write_text(source)
    ok, binary, log = PyFasmCompiler().compile_file(str(entry), strict=True, keep_asm=False)
    assert ok, log
    result = subprocess.run([binary], capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == ['20 40 10 50 1 30', '4 2 5 6']
