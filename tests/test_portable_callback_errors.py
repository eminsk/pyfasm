"""The shared portable GUI runtime must stop at uncaught callback errors."""
import pytest
import re

from pyfasm import PyFasmCompiler


@pytest.mark.parametrize('target', ['linux', 'macos', 'myos'])
@pytest.mark.parametrize('closure', [False, True])
def test_portable_gui_callbacks_terminate_on_native_error(target, closure):
    callback = 'make()' if closure else 'fail'
    compiler = PyFasmCompiler()
    source = f'''
import tkinter as tk

def fail():
    raise

def make():
    def callback():
        raise
    return callback

def main() -> int:
    root = tk.Tk()
    root.after(1, {callback})
    root.mainloop()
    return 0
'''
    asm = compiler.compile_source_to_asm(source, target=target, strict=True)

    asm = asm.replace('\r\n', '\n')
    callback = asm.split('_pyfasm_invoke_cb:\n', 1)[1].split('\n\n', 1)[0]
    guards = re.findall(
        r'call\s+rax\s*\n\s*test\s+edx,\s*edx\s*\n'
        r'\s*jnz\s+_pyfasm_unhandled_native_exception', callback)
    assert len(guards) == 2
    assert re.search(r'jz\s+\.icb_noop', callback)
    assert re.search(r'jb\s+\.icb_noop', callback)
    assert re.search(r'test\s+edx,\s*edx\s*\n\s*jnz\s+_pyfasm_unhandled_native_exception', callback)
    assert re.search(r'\.icb_noop:\s*\n\s*xor\s+edx,\s*edx', callback)
    assert '_pyfasm_unhandled_native_exception:' in asm
