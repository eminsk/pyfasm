"""Compare project imports with CPython on the host target."""
import os
import subprocess
import sys

import pytest

from pyfasm.compiler import PyFasmCompiler


if os.name == "nt":
    TARGET = "win64"
    BINARY_NAME = "native.exe"
elif sys.platform == "darwin":
    TARGET = "macos"
    BINARY_NAME = "native.macho"
else:
    TARGET = "linux"
    BINARY_NAME = "native"


def cli(*args):
    cmd_args = [sys.executable, "-m", "pyfasm", *args]
    if "--profile" not in args:
        cmd_args.extend(["--profile", "pure"])
    cmd_args.extend(["--target", TARGET])
    return subprocess.run(
        cmd_args,
        check=False,
        capture_output=True,
        text=True,
        timeout=60,
    )


def write_project(root, sources):
    for name, source in sources.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(source + "\n", encoding="utf-8")
    return root / "main.py"


def compare(entry, *flags):
    binary = entry.parent / BINARY_NAME
    expected = subprocess.run(
        [sys.executable, entry],
        check=False,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert expected.returncode == 0, expected.stderr
    for command in [("check",), ("emit-asm",), ("compile", "-o", binary)]:
        result = cli(*command, entry, "--strict", *flags)
        assert result.returncode == 0, result.stdout + result.stderr
    actual = subprocess.run(
        [binary],
        check=False,
        capture_output=True,
        text=True,
        timeout=15,
    )
    if actual.returncode != 0 and sys.platform == "darwin":
        diagnostics = []
        commands = [
            ["file", str(binary)],
            ["otool", "-hv", str(binary)],
            ["otool", "-l", str(binary)],
            ["codesign", "-dvvv", str(binary)],
            ["codesign", "--verify", "--verbose=4", str(binary)],
            ["xattr", "-l", str(binary)],
        ]
        for command in commands:
            result = subprocess.run(
                command,
                check=False,
                capture_output=True,
                text=True,
                timeout=15,
            )
            diagnostics.append(
                "$ " + " ".join(command) + "\n"
                + result.stdout[-8000:]
                + result.stderr[-8000:]
            )
        pytest.fail(
            "native executable failed with returncode "
            f"{actual.returncode}:\n{''.join(diagnostics)}"
        )
    assert (actual.stdout, actual.stderr, actual.returncode) == (
        expected.stdout,
        expected.stderr,
        0,
    )


A = "n=11\ndef f(): return n"
B = "n=22\ndef f(): return n"


def test_macos_static_macho_kernel_probe(tmp_path):
    """Keep the static LC_UNIXTHREAD loader contract independently testable."""
    import struct

    asm = r"""
format binary as 'macho'
use64
org 0x400000

mach_header:
    dd 0xFEEDFACF
    dd 0x01000007
    dd 0x00000003
    dd 0x00000002
    dd 5
    dd sizeof_cmds
    dd 0x00000001
    dd 0

commands_start:
    dd 0x19
    dd 72
    db '__PAGEZERO', 0,0,0,0,0,0
    dq 0
    dq mach_header
    dq 0
    dq 0
    dd 0
    dd 0
    dd 0
    dd 0

    dd 0x19
    dd 72 + 80
    db '__TEXT', 0,0,0,0,0,0,0,0,0,0
    dq mach_header
    dq linkedit_start - mach_header
    dq 0
    dq linkedit_start - mach_header
    dd 5
    dd 5
    dd 1
    dd 0

    db '__text', 0,0,0,0,0,0,0,0,0,0
    db '__TEXT', 0,0,0,0,0,0,0,0,0,0
    dq code_start
    dq code_end - code_start
    dd code_start - mach_header
    dd 4
    dd 0
    dd 0
    dd 0x80000400
    dd 0, 0, 0

    dd 0x19
    dd 72
    db '__LINKEDIT', 0,0,0,0,0,0
    dq linkedit_start
    dq 0x4000
    dq linkedit_start - mach_header
    dq file_end - linkedit_start
    dd 1
    dd 1
    dd 0
    dd 0

    dd 0x32
    dd 24
    dd 1
    dd 0x000B0000
    dd 0x000B0000
    dd 0

    dd 0x5
    dd 16 + 168
    dd 4
    dd 42
    dq 0,0,0,0,0,0,0,0
    dq 0,0,0,0,0,0,0,0
    dq start
    dq 0
    dq 0,0,0

sizeof_cmds = $ - commands_start
rb 32
align 16
code_start = $
start:
    mov eax, 0x2000001
    xor edi, edi
    syscall
    ud2
code_end:

align 16384
linkedit_start:
    dq 0, 0
file_end:
"""
    out = tmp_path / "static_probe.macho"
    ok, log = PyFasmCompiler().fasm_runner.assemble(asm, str(out), keep_asm=True)
    assert ok, log

    content = out.read_bytes()
    magic, cputype, _, filetype, ncmds, sizeofcmds, _, _ = struct.unpack_from("<8I", content)
    assert magic == 0xFEEDFACF
    assert cputype == 0x01000007
    assert filetype == 2
    assert ncmds == 5
    assert content[32 + sizeofcmds : 32 + sizeofcmds + 32] == b"\x00" * 32

    segments = {}
    offset = 32
    for _ in range(ncmds):
        cmd, cmdsize = struct.unpack_from("<II", content, offset)
        if cmd == 0x19:
            segname = content[offset + 8 : offset + 24].split(b"\x00", 1)[0].decode("ascii")
            segments[segname] = struct.unpack_from("<QQQQII", content, offset + 24)
        offset += cmdsize
    assert offset == 32 + sizeofcmds
    assert segments["__PAGEZERO"] == (0, 0x400000, 0, 0, 0, 0)
    assert segments["__TEXT"][0] == 0x400000
    assert segments["__TEXT"][4:6] == (5, 5)
    assert segments["__LINKEDIT"][4:6] == (1, 1)
    assert segments["__LINKEDIT"][2] + segments["__LINKEDIT"][3] == len(content)

    if sys.platform != "darwin":
        pytest.skip("macOS-only Mach-O execution and codesign verification")

    os.chmod(out, 0o755)
    sign = subprocess.run(
        ["codesign", "-s", "-", "-f", str(out)],
        check=False,
        capture_output=True,
        text=True,
        timeout=15,
    )
    if sign.returncode != 0:
        pytest.fail(
            "static Mach-O probe could not be ad-hoc signed:\n"
            f"returncode={sign.returncode} stdout={sign.stdout!r} stderr={sign.stderr!r}"
        )
    verify = subprocess.run(
        ["codesign", "--verify", "--strict", "--verbose=2", str(out)],
        check=False,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert verify.returncode == 0, (
        f"codesign verify failed: rc={verify.returncode} stdout={verify.stdout!r} stderr={verify.stderr!r}"
    )
    result = subprocess.run(
        [str(out)], check=False, capture_output=True, text=True, timeout=15
    )
    if result.returncode != 0:
        pytest.fail(
            "static Mach-O probe failed:\n"
            f"returncode={result.returncode} stdout={result.stdout!r} stderr={result.stderr!r}\n"
            f"codesign returncode={sign.returncode} stdout={sign.stdout!r} stderr={sign.stderr!r}\n"
        )
    assert (result.returncode, result.stdout, result.stderr) == (0, "", "")


@pytest.mark.parametrize(
    "main",
    [
        "import a,b; print(a.f(),b.f())",
        "import b,a; print(a.f(),b.f())",
        "import b as y, a as x; print(x.f(),y.f())",
        "from a import f as x; from b import f as y; print(x(),y())",
        "def g():\n import a as x\n return x.f()\nimport b as x; print(g(),x.f())",
    ],
)
def test_distinct_modules(tmp_path, main):
    compare(write_project(tmp_path, {"main.py": main, "a.py": A, "b.py": B}))


@pytest.mark.parametrize(
    "sources",
    [
        {"main.py": "print(1); import a; print(3)", "a.py": "print(2)"},
        {"main.py": "def g(): import a\nprint(3)", "a.py": "print(2)"},
        {
            "main.py": "import p.a,q.a; print(p.a.f(),q.a.f())",
            "p/a.py": A,
            "q/a.py": B,
            "p/__init__.py": "print(1)",
            "q/__init__.py": "print(2)",
        },
        {
            "main.py": "from p.q import b; print(b.g())",
            "p/__init__.py": "print(1)",
            "p/a.py": A,
            "p/q/__init__.py": "print(2)",
            "p/q/b.py": "from ..a import f\ndef g(): return f()",
        },
        {
            "main.py": "import a,b,a; print(4)",
            "a.py": "import c; print(2)",
            "b.py": "import c; print(3)",
            "c.py": "print(1)",
        },
        {
            "main.py": "import a; print(3)",
            "a.py": "import b; print(2)",
            "b.py": "import a; print(1)",
        },
    ],
)
def test_import_execution(tmp_path, sources):
    compare(write_project(tmp_path, sources))
