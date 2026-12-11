"""Exercise unchanged Tetris gameplay headlessly, or compare original native math."""
import argparse
import ast
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys


def native_checks(entry, work):
    from pyfasm import PyFasmCompiler
    tree = ast.parse(entry.read_text(encoding='utf-8'))
    nodes = [node for node in tree.body if isinstance(node, ast.FunctionDef)
             and node.name in {'clamp_color', 'lighten', 'darken'}]
    source = 'from typing import Tuple\n' + ast.unparse(ast.Module(body=nodes, type_ignores=[]))
    source += '''
def main():
    for factor in [-1.0, 0.0, 0.25, 0.5, 1.0, 2.0]:
        a = lighten((20, 100, 240), factor)
        b = darken((20, 100, 240), factor)
        print(a[0], a[1], a[2], b[0], b[1], b[2])
    a = clamp_color(-30, 125, 300)
    print(a[0], a[1], a[2])
    a = lighten((20, 100, 240))
    b = darken((20, 100, 240))
    print(a[0], a[1], a[2], b[0], b[1], b[2])
    return 0
if __name__ == '__main__':
    main()
'''
    work.mkdir(parents=True, exist_ok=True)
    probe = work / 'original_logic.py'
    probe.write_text(source, encoding='utf-8')
    expected = subprocess.run([sys.executable, '-B', str(probe)], capture_output=True,
                              text=True, check=True).stdout
    ok, binary, log = PyFasmCompiler().compile_file(str(probe), strict=True, keep_asm=True)
    assert ok, log
    result = subprocess.run([binary], capture_output=True, text=True, timeout=15)
    (work / 'reference-output.txt').write_text(expected, encoding='utf-8')
    (work / 'native-output.txt').write_text(result.stdout, encoding='utf-8')
    assert result.returncode == 0, result
    assert result.stdout.split() == expected.split(), (expected, result.stdout)
    print('PASS: original color functions match CPython exactly')


def game_checks(entry, work):
    os.environ.update(SDL_VIDEODRIVER='dummy', SDL_AUDIODRIVER='dummy',
                      PYGAME_HIDE_SUPPORT_PROMPT='1')
    work.mkdir(parents=True, exist_ok=True)
    save = work / 'highscore.json'
    if save.exists():
        save.unlink()
    spec = importlib.util.spec_from_file_location('audited_tetris', entry)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    # Isolate persistence only; game logic and source remain unchanged.
    module.HIGHSCORE_FILE = str(save)
    import pygame
    game = module.TetrisGame()
    checks = []

    def frame(name):
        game.update(1 / 60)
        game.render()
        assert game.screen.get_size() == (module.WINDOW_WIDTH, module.WINDOW_HEIGHT)
        checks.append(name)

    def key(code):
        pygame.event.post(pygame.event.Event(pygame.KEYDOWN, key=code))
        assert game.handle_events()
        pygame.event.post(pygame.event.Event(pygame.KEYUP, key=code))
        assert game.handle_events()

    try:
        assert game.state == 'MENU'
        frame('menu')
        assert game.sound.available and len(game.sound.sounds) == 11
        frame('eleven-generated-sounds')
        key(pygame.K_RETURN)
        assert game.state == 'PLAYING' and len(game.next_queue) == 4
        frame('start')
        game.bag.clear()
        kinds = [game._pop_next_kind() for _ in range(14)]
        assert set(kinds[:7]) == set(module.SHAPES) == set(kinds[7:])
        frame('seven-bag')
        game._spawn_piece('T')
        x = game.current.x
        key(pygame.K_LEFT)
        assert game.current.x == x - 1
        key(pygame.K_RIGHT)
        assert game.current.x == x
        frame('horizontal-keyboard')
        cells = game.current.cells()
        key(pygame.K_UP)
        assert game.current.rotation == 1 and game.current.cells() != cells
        key(pygame.K_z)
        assert game.current.rotation == 0 and game.current.cells() == cells
        frame('rotation-both-directions')
        while game.move_horizontal(-1):
            pass
        assert not game._is_valid(game.current, dx=-1)
        frame('wall-collision')
        ghost = game.show_ghost
        key(pygame.K_g)
        assert game.show_ghost != ghost
        frame('ghost-toggle')
        kind = game.current.kind
        key(pygame.K_c)
        assert game.hold_kind == kind and game.hold_used
        held, current = game.hold_kind, game.current
        key(pygame.K_c)
        assert game.hold_kind == held and game.current is current
        frame('hold-once-per-piece')
        key(pygame.K_SPACE)
        assert sum(cell is not None for row in game.grid for cell in row) == 4
        assert game.score > 0 and not game.hold_used
        frame('hard-drop-and-lock')
        key(pygame.K_p)
        assert game.state == 'PAUSED'
        y = game.current.y
        frame('pause')
        assert game.current.y == y
        key(pygame.K_p)
        assert game.state == 'PLAYING'
        frame('resume')
        enabled = game.sound.enabled
        key(pygame.K_m)
        assert game.sound.enabled != enabled
        frame('sound-toggle')
        game.reset_game()
        # Prepare a four-line well, then let the original hard-drop/lock logic clear it.
        for row in range(module.TOTAL_ROWS - 4, module.TOTAL_ROWS):
            game.grid[row] = [(40, 80, 120)] * module.GRID_COLS
            game.grid[row][4] = None
        game._spawn_piece('I')
        game.current.rotation = 1
        game.current.x = 2
        assert game._is_valid(game.current)
        key(pygame.K_SPACE)
        assert game.state == 'LINE_CLEAR' and len(game.clearing_rows) == 4
        assert game.score >= 800 and game.back_to_back
        frame('four-line-clear-animation')
        game.update(module.LINE_CLEAR_DURATION + 0.1)
        assert game.lines == 4 and game.state == 'PLAYING'
        assert all(cell is None for row in game.grid for cell in row)
        frame('four-lines-removed')
        # Occupy the spawn area to exercise the original game-over detection.
        game.grid = [[(10, 20, 30)] * module.GRID_COLS for _ in range(module.TOTAL_ROWS)]
        game._spawn_piece('T')
        assert game.state == 'GAME_OVER'
        frame('blocked-spawn-game-over')
        assert json.loads(save.read_text(encoding='utf-8'))['high_score'] == game.high_score
        frame('persisted-highscore')
        key(pygame.K_RETURN)
        assert game.state == 'PLAYING' and game.score == 0
        frame('restart')
        pygame.event.post(pygame.event.Event(pygame.QUIT))
        assert not game.handle_events()
        print(json.dumps({'checks': checks, 'sound_count': len(game.sound.sounds),
                          'prefix': sys.prefix, 'pygame': pygame.__file__, 'entry': str(entry),
                          'source_sha256': hashlib.sha256(entry.read_bytes()).hexdigest()}))
    finally:
        pygame.quit()


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--entry', type=Path, default=Path(__file__).with_name('tetris.py'))
    parser.add_argument('--work-dir', type=Path, default=Path('scratch/tetris-audit'))
    parser.add_argument('--native', action='store_true')
    options = parser.parse_args()
    (native_checks if options.native else game_checks)(options.entry.resolve(), options.work_dir.resolve())
