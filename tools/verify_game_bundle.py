"""Run a headless game audit EXE with isolated Python settings and check provenance."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('executable', type=Path)
    parser.add_argument('source', type=Path)
    parser.add_argument('--checks', type=int, required=True)
    options = parser.parse_args()
    executable = options.executable.resolve()
    environment = os.environ.copy()
    environment.update(PATH=str(Path(os.environ['SystemRoot']) / 'System32'),
                       PYTHONHOME='Z:/unavailable', PYTHONPATH='Z:/unavailable',
                       LOCALAPPDATA=str(executable.parent / 'runtime-cache'))
    result = subprocess.run([str(executable)], capture_output=True, text=True,
                            encoding='utf-8', env=environment, timeout=90)
    assert result.returncode == 0, (result.returncode, result.stdout, result.stderr)
    report = json.loads(result.stdout)
    assert len(report['checks']) == options.checks, report
    prefix = Path(report['prefix']).resolve()
    assert prefix.name == '_runtime', report
    assert prefix in Path(report['pygame']).resolve().parents, report
    assert executable.parent in Path(report['entry']).resolve().parents, report
    assert report['source_sha256'] == hashlib.sha256(options.source.read_bytes()).hexdigest()
    (executable.parent / 'bundle-report.json').write_text(
        json.dumps(report, indent=2), encoding='utf-8')
    print(json.dumps(report))
    print('PASS: bundled CPython/Pygame, unchanged source, isolated environment')


if __name__ == '__main__':
    main()
