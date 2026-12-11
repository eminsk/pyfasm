"""Dynamic placement must update the Rect geometry used by drawing and hit tests."""
import subprocess

from pyfasm import PyFasmCompiler


def test_dynamic_rect_anchor_matches_python_geometry(tmp_path):
    source = '''import pygame

def place(rect, anchor, point):
    setattr(rect, anchor, point)

def main():
    rect = pygame.Rect(0, 0, 31, 19)
    anchors = ["topleft", "topright", "bottomleft", "bottomright", "center", "midtop", "midbottom", "midleft", "midright"]
    for anchor in anchors:
        place(rect, anchor, (101, 203))
        point = getattr(rect, anchor)
        print(anchor, rect.x, rect.y, point[0], point[1])
    setattr(rect, "size", (11, 7))
    setattr(rect, "right", 50)
    setattr(rect, "bottom", 60)
    print("SCALAR", rect.x, rect.y, rect.width, rect.height)
    setattr(rect, "centerx", 80)
    setattr(rect, "centery", 90)
    print("CENTER", rect.x, rect.y)
    return 0
'''
    entry = tmp_path / "main.py"
    entry.write_text(source)
    ok, binary, log = PyFasmCompiler().compile_file(str(entry), keep_asm=False, strict=True)
    assert ok, log
    result = subprocess.run([binary], capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == [
        "topleft 101 203 101 203", "topright 70 203 101 203",
        "bottomleft 101 184 101 203", "bottomright 70 184 101 203",
        "center 86 194 101 203", "midtop 86 203 101 203",
        "midbottom 86 184 101 203", "midleft 101 194 101 203",
        "midright 70 194 101 203", "SCALAR 39 53 11 7", "CENTER 75 87",
    ]
