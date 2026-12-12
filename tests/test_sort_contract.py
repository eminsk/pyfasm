"""Native sorting must bind arguments without dropping callbacks or side effects."""
import pytest

from pyfasm import PyFasmCompileError, PyFasmCompiler
from test_native_exception_propagation import assert_matches


@pytest.mark.parametrize('expression', [
    'sorted()', 'sorted([2, 1], [3])', 'sorted(*[[2, 1]])',
    'sorted([2, 1], key=abs)', 'sorted([2, 1], key=lambda x: -x)',
    'sorted([2, 1], unknown=True)', 'sorted([2, 1], **{})',
    'sorted([2, 1], reverse="yes")', 'sorted([2, 1], reverse=1.0)',
    'sorted([2, 1], reverse=None)', 'sorted(42)', 'sorted("ba")',
    'sorted({2, 1})', 'sorted([1, "two"])',
    'values.sort(True)', 'values.sort(key=abs)',
    'values.sort(**{})', 'values.sort(reverse=[])',
])
@pytest.mark.parametrize('strict', [False, True])
def test_unsupported_sorting_forms_have_source_diagnostics(tmp_path, expression, strict):
    source = 'def main():\n    values = [2, 1]\n    ' + expression + '\n'
    compiler = PyFasmCompiler()
    with pytest.raises(PyFasmCompileError):
        compiler.compile_source_to_asm(source, strict=strict)
    entry = tmp_path / 'main.py'
    entry.write_text(source, encoding='utf-8')
    ok, report = compiler.check_file(str(entry), strict=strict)
    assert not ok
    diagnostic = next(error for error in report.errors if error.code == 'E3005')
    assert diagnostic.file_path == str(entry)
    assert diagnostic.lineno == 3
    assert diagnostic.col_offset
    assert expression in diagnostic.source_line
    assert '--include-runtime' in diagnostic.hint


@pytest.mark.parametrize('reverse', ['False', 'True', '0', '-7', '2'])
def test_signed_integers_dynamic_reverse_and_copy_semantics(tmp_path, reverse):
    assert_matches(tmp_path, '''
def direction() -> int:
    print("reverse evaluated")
    return REVERSE
'''.replace('REVERSE', reverse), '''
    values = [9223372036854775807, 65536, -9, -65537, 65536, 0]
    result = sorted(values, key=None, reverse=direction())
    print(result)
    print(values)
    print(result is values)
    print(values.sort(reverse=direction(), key=None) is None)
    print(values)
    print(sorted([], reverse=direction()))
    return 0
''')


def test_reverse_side_effects_precede_mutation_and_use_captured_receiver(tmp_path):
    assert_matches(tmp_path, '''
def get_values(values: list[int]) -> list[int]:
    print("receiver")
    return values

def direction(values: list[int]) -> int:
    print(values)
    values.append(-10)
    return 1
''', '''
    values = [3, 1, 2]
    print(sorted(get_values(values), reverse=direction(values)))
    print(values)
    print(get_values(values).sort(reverse=direction(values)) is None)
    print(values)
    return 0
''')


@pytest.mark.parametrize('operation', [
    'sorted(values, reverse=fail(original))',
    'values.sort(reverse=fail(original))',
])
def test_reverse_failure_preserves_identity_and_input(tmp_path, operation):
    assert_matches(tmp_path, '''
def fail(error: Exception) -> int:
    raise error
''', f'''
    values = [3, 1, 2]
    original = ValueError("direction")
    try:
        {operation}
    except ValueError as caught:
        print(caught is original)
        print(values)
    print(sorted(values))
    return 0
''')


def test_reverse_evaluated_before_generator_consumption(tmp_path):
    assert_matches(tmp_path, '''
def values():
    print("iteration")
    yield -99999
    yield 99999

def direction() -> bool:
    print("reverse")
    return True
''', '''
    print(sorted(values(), reverse=direction()))
    return 0
''')


def test_string_and_tuple_sorting(tmp_path):
    assert_matches(tmp_path, '', '''
    words = ["Я", "A", "яблоко", "a", "A"]
    reverse = True
    print(sorted(words, reverse=reverse))
    print(words.sort(reverse=reverse) is None)
    print(words)
    print(sorted((99999, -99999, 4), reverse=reverse))
    print(sorted({"b": 1, "a": 2}, reverse=reverse))
    floats = [3.0, -2.0, 1.0]
    floats = sorted(floats)
    print(floats[0] == -2.0, floats[1] == 1.0, floats[2] == 3.0)
    floats.sort(reverse=True)
    print(floats[0] == 3.0, floats[1] == 1.0, floats[2] == -2.0)
    return 0
''')


def test_generator_sort_infers_yielded_item_type(tmp_path):
    assert_matches(tmp_path, '''
def words():
    yield "pear"
    yield "Apple"
    yield "apple"
''', '''
    print(sorted(words()))
    iterator = words()
    print(sorted(iterator, reverse=True))
    return 0
''')


@pytest.mark.parametrize('target', ['win64', 'linux', 'macos', 'myos'])
def test_sort_helpers_are_portable(target):
    assembly = PyFasmCompiler().compile_source_to_asm('''
def main():
    values = [99999, -99999]
    reverse = True
    values.sort(reverse=reverse)
    print(sorted(values, reverse=reverse))
''', target=target, strict=True)
    assert 'call _pyfasm_list_sort_int' in assembly
    assert 'call _pyfasm_list_sort_float' in assembly or '_pyfasm_list_sort_float:' in assembly
    assert '_pyfasm_list_sort_int:' in assembly
    assert 'call _pyfasm_sort_copy' in assembly
    assert '_pyfasm_sort_copy:' in assembly
