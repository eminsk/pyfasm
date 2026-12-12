"""Exceptions from user-defined repr callbacks must cross runtime helpers."""
import re

import pytest

from pyfasm import PyFasmCompiler
from test_native_exception_propagation import assert_matches


def test_list_repr_error_propagates_through_print_runtime(tmp_path):
    assert_matches(tmp_path, '''
def reraise():
    raise

class Broken:
    def __repr__(self) -> str:
        reraise()
        return "unreachable"
''', '''
    original = ValueError("repr")
    try:
        raise original
    except ValueError:
        try:
            print([Broken()])
        except ValueError as error:
            print(error is original)
        print("after")
    return 0
''')


def test_list_repr_success_matches_cpython(tmp_path):
    assert_matches(tmp_path, '''
class Item:
    def __init__(self, name: str):
        self.name = name
    def __repr__(self) -> str:
        return f"Item({self.name!r})"
''', '''
    print([Item("first"), Item("second")])
    return 0
''')


@pytest.mark.parametrize('target', ['win64', 'linux', 'macos', 'myos'])
def test_checked_list_repr_adapter_is_emitted_for_each_runtime(target):
    asm = PyFasmCompiler().compile_source_to_asm('''
class Item:
    def __repr__(self) -> str:
        raise
def main():
    print([Item()])
''', target=target, strict=True).replace('\r\n', '\n')

    assert 'call _pyfasm_list_to_str_with_checked' in asm
    helper = asm.split('_pyfasm_list_to_str_with_checked:\n', 1)[1]
    callback = re.search(
        r'call\s+r14\s*\n\s*test\s+edx,\s*edx\s*\n'
        r'\s*jnz\s+\.ltsw_ret', helper)
    assert callback
