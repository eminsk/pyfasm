import sys
import pytest

from pyfasm import PyFasmCompiler
from pyfasm.module_discovery import is_native_stdlib_module


def test_native_stdlib_is_identified_without_importing_user_code(tmp_path):
    if sys.implementation.name == 'cpython':
        assert is_native_stdlib_module('array')
    assert is_native_stdlib_module('sys')
    assert not is_native_stdlib_module('pyfasm_nonexistent_module_zz')
    assert not is_native_stdlib_module('json')
    (tmp_path / 'array.py').write_text('raise RuntimeError("must not import")\n')
    entry = tmp_path / 'main.py'
    entry.write_text('import array\ndef main():\n    return 0\n')
    ok, report = PyFasmCompiler().check_file(str(entry), strict=True)
    # A project module wins over the stdlib classification; parsing never imports it.
    assert not any(d.code == 'E2005' for d in report.errors)


def test_native_stdlib_import_reports_unsupported_instead_of_missing(tmp_path):
    if not is_native_stdlib_module('array'):
        pytest.skip('This interpreter implements array without a native extension')
    entry = tmp_path / 'main.py'
    entry.write_text('import array\ndef main():\n    return 0\n')
    ok, report = PyFasmCompiler().check_file(str(entry), strict=True)
    assert not ok
    assert any(d.code == 'E2005' for d in report.errors)
    assert not any(d.code == 'E2006' for d in report.errors)
