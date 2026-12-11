"""Runtime packaging must run independently of developer Python paths."""
import json
import os
from pathlib import Path
import subprocess
import sys
import zipfile

import pytest

from pyfasm import ProjectBundler
from pyfasm.python_runtime import WindowsPythonRuntime


def test_runtime_collector_keeps_package_data_metadata_and_editable_sources(tmp_path):
    base = tmp_path / 'python'
    site = tmp_path / 'env' / 'Lib' / 'site-packages'
    editable = tmp_path / 'editable' / 'src'
    files = {
        base / 'python.exe': b'python',
        base / 'python312.dll': b'dll',
        base / 'Lib' / 'encodings' / '__init__.py': b'',
        site / 'example' / 'native.pyd': b'extension',
        site / 'example' / 'themes' / 'blue.json': b'{}',
        site / 'example-1.0.dist-info' / 'METADATA': b'Name: example\nVersion: 1.0\n',
        editable / 'local_package' / '__init__.py': b'value = 42',
        site / 'example' / '__pycache__' / 'cached.pyc': b'skip',
    }
    for path, content in files.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
    runtime = object.__new__(WindowsPythonRuntime)
    runtime.base = base
    runtime.project = tmp_path / 'project'
    runtime.entry = runtime.project / 'main.py'
    runtime.info = {'stdlib': str(base / 'Lib'), 'sites': [str(site)],
                    'search_paths': [str(base / 'Lib'), str(site), str(editable)]}
    collected = dict((archive, source.read_bytes()) for source, archive in runtime.files())
    assert collected['_runtime/Lib/site-packages/example/native.pyd'] == b'extension'
    assert collected['_runtime/Lib/site-packages/example/themes/blue.json'] == b'{}'
    assert collected['_runtime/Lib/site-packages/local_package/__init__.py'] == b'value = 42'
    assert '_runtime/Lib/site-packages/example-1.0.dist-info/METADATA' in collected
    assert not any('__pycache__' in path for path in collected)


def test_runtime_options_are_validated_before_assembly(tmp_path):
    (tmp_path / "main.py").write_text("print(42)\n")
    bundler = ProjectBundler()
    for options in (
        {"include_runtime": True, "target": "linux"},
        {"include_runtime": True, "onefile": False},
        {"python_executable": sys.executable},
    ):
        ok, _, log = bundler.bundle(str(tmp_path), **options)
        assert not ok and log


@pytest.mark.skipif(sys.platform != "win32" or sys.implementation.name != "cpython",
                    reason="Windows CPython runtime integration")
def test_runtime_runs_with_clean_path_unicode_and_arguments(tmp_path):
    project = tmp_path / "source"
    project.mkdir()
    (project / "main.py").write_text(
        "import sys, json, sqlite3, ssl, tkinter\n"
        "from pathlib import Path\n"
        "print(json.dumps({'argv': sys.argv[1:], 'prefix': sys.prefix, 'base': sys.base_prefix, "
        "'module': sqlite3.__file__, 'tls': ssl.OPENSSL_VERSION, "
        "'tcl': tkinter.Tcl().eval('info patchlevel')}))\n"
        "raise SystemExit(7)\n", encoding="utf-8",
    )
    output = tmp_path / "выход" / "программа.exe"
    bundler = ProjectBundler()
    ok, binary, log = bundler.bundle(str(project), output_exe=str(output),
                                    include_runtime=True, python_executable=sys.executable)
    assert ok, log
    with zipfile.ZipFile(binary) as payload:
        assert '_runtime/python.exe' in payload.namelist()
        assert '_runtime/Lib/encodings/__init__.py' in payload.namelist()
        assert not any(name.endswith('pyvenv.cfg') for name in payload.namelist())
        manifest = json.loads(payload.read('pyfasm-runtime.json'))
        assert manifest['bits'] == 64 and manifest['backend'] == 'cpython'
    env = os.environ.copy()
    env['PATH'] = str(Path(os.environ['SystemRoot']) / 'System32')
    env['PYTHONHOME'] = 'Z:/not/a/python'
    env['PYTHONPATH'] = 'Z:/not/a/module'
    env['LOCALAPPDATA'] = str(tmp_path / 'isolated-cache')
    arguments = ['два слова', '', 'a"b', 'x&y|z', 'trailing\\', '100%']
    result = subprocess.run([binary, *arguments], capture_output=True, text=True,
                            encoding='utf-8', env=env, timeout=90)
    assert result.returncode == 7, result.stderr
    report = json.loads(result.stdout)
    assert report['argv'] == arguments
    assert Path(report['prefix']).name == '_runtime'
    assert report['base'] == report['prefix']
    assert '_runtime' in report['module']
    assert report['tls'] and report['tcl']


@pytest.mark.skipif(sys.platform != "win32" or sys.implementation.name != "cpython",
                    reason="Windows CPython runtime discovery")
def test_runtime_reports_missing_dependency_before_creating_output(tmp_path):
    (tmp_path / 'main.py').write_text('import pyfasm_missing_dependency_test_zz\n')
    output = tmp_path / 'output.exe'
    ok, _, log = ProjectBundler().bundle(str(tmp_path), output_exe=str(output),
                                        include_runtime=True, python_executable=sys.executable)
    assert not ok
    assert 'Missing project dependencies' in log
    assert not output.exists()
