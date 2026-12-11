"""Differential and SDL-dummy validation of an unchanged 2048 game source."""
import argparse
import ast
import hashlib
import importlib.util
import json
import math
import os
from pathlib import Path
import subprocess
import sys


def native_checks(entry, work):
    from pyfasm import PyFasmCompiler
    tree = ast.parse(entry.read_text(encoding='utf-8'))
    names = {'clamp', 'ease_out_cubic', 'ease_out_back', 'lerp', 'blend_color'}
    nodes = [node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name in names]
    original = next(node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == 'Game2048')
    method = next(node for node in original.body if isinstance(node, ast.FunctionDef) and node.name == '_has_valid_moves')
    nodes.append(ast.ClassDef(name='MoveChecker', bases=[], keywords=[], body=[method], decorator_list=[]))
    source = 'from typing import Tuple, List\n' + ast.unparse(ast.fix_missing_locations(ast.Module(body=nodes, type_ignores=[])))
    source += '''
def main():
    for t in [-1.0, 0.0, 0.25, 0.5, 0.75, 1.0, 2.0]:
        print(clamp(t, 0.0, 1.0))
        print(ease_out_cubic(t))
        print(ease_out_back(t))
        print(ease_out_back(t, 2.0))
        rgb = blend_color((20, 40, 60), (100, 120, 140), t)
        print(rgb[0], rgb[1], rgb[2])
    checker = MoveChecker()
    print(int(checker._has_valid_moves([[2, 4], [8, 16]])))
    print(int(checker._has_valid_moves([[2, 2], [8, 16]])))
    print(int(checker._has_valid_moves([[2, 4], [2, 16]])))
    print(int(checker._has_valid_moves([[2, 4], [8, 0]])))
    return 0
if __name__ == '__main__':
    main()
'''
    work.mkdir(parents=True, exist_ok=True)
    probe = work / 'original_logic.py'
    probe.write_text(source, encoding='utf-8')
    expected = subprocess.run([sys.executable, '-B', str(probe)], capture_output=True, text=True, check=True).stdout
    ok, binary, log = PyFasmCompiler().compile_file(str(probe), strict=True, keep_asm=True)
    assert ok, log
    actual = subprocess.run([binary], capture_output=True, text=True, timeout=15)
    (work / 'native-output.txt').write_text(actual.stdout, encoding='utf-8')
    (work / 'reference-output.txt').write_text(expected, encoding='utf-8')
    print('CPython:\n' + expected + 'Native:\n' + actual.stdout)
    assert actual.returncode == 0, actual.returncode
    expected_numbers, actual_numbers = list(map(float, expected.split())), list(map(float, actual.stdout.split()))
    assert len(expected_numbers) == len(actual_numbers)
    for index, (reference, result) in enumerate(zip(expected_numbers, actual_numbers)):
        # Native print currently formats non-integral floats with six decimals.
        # Allow half one printed decimal unit, not a relative arithmetic error.
        assert math.isclose(reference, result, rel_tol=0, abs_tol=0.500001e-6), (index, reference, result)
    print('PASS: native original math and legal-move logic agree with CPython')


def game_checks(entry, work):
    os.environ['SDL_VIDEODRIVER'] = 'dummy'
    os.environ['SDL_AUDIODRIVER'] = 'dummy'
    os.environ['PYGAME_HIDE_SUPPORT_PROMPT'] = '1'
    work.mkdir(parents=True, exist_ok=True)
    save = work / 'save.json'
    if save.exists():
        save.unlink()
    spec = importlib.util.spec_from_file_location('audited_2048', entry)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    # Redirect persistence before constructing the original controller. User saves
    # must not be read or overwritten by automated tests.
    module.SAVE_FILE_PATH = str(save)
    import pygame
    game = module.Game2048()
    checks = []

    def frame(name):
        game._update(1 / 60)
        game._render()
        assert game.screen.get_size() == (module.WINDOW_WIDTH, module.WINDOW_HEIGHT)
        checks.append(name)

    def board(rows):
        game.new_game(play_sound=False)
        game.board = [list(row) for row in rows]
        game.pop_anims.clear()

    def key(code):
        pygame.event.post(pygame.event.Event(pygame.KEYDOWN, key=code))
        assert game._handle_events()

    try:
        frame('initial-board')
        assert sum(value != 0 for row in game.board for value in row) == 2
        for direction, keycode, expected in [
            ('left', pygame.K_LEFT, [4, 4, 0, 0]),
            ('right', pygame.K_RIGHT, [0, 0, 4, 4]),
        ]:
            rows = [[2, 2, 2, 2], [0]*4, [0]*4, [0]*4]
            board(rows)
            key(keycode)
            assert game.pending_board[0] == expected
            assert game.pending_score_gain == 8
            frame('merge-' + direction)
            game._finish_slide_immediately()
            assert game.score == 8 and game.moves_count == 1
            key(pygame.K_z)
            assert game.board == rows and game.score == 0 and game.moves_count == 0
            frame('undo-' + direction)
        for direction, keycode, expected_column in [
            ('up', pygame.K_UP, [4, 4, 0, 0]), ('down', pygame.K_DOWN, [0, 0, 4, 4]),
        ]:
            board([[2, 0, 0, 0]]*4)
            key(keycode)
            assert [row[0] for row in game.pending_board] == expected_column
            game._finish_slide_immediately()
            assert game.score == 8
            frame('merge-' + direction)
        board([[2, 0, 0, 0], [0]*4, [0]*4, [0]*4])
        assert not game.move('left') and not game.history
        frame('no-op-no-history')
        board([[1024, 1024, 0, 0], [0]*4, [0]*4, [0]*4])
        key(pygame.K_LEFT)
        game._finish_slide_immediately()
        assert game.show_win_overlay and game.score == 2048
        frame('victory')
        key(pygame.K_RETURN)
        assert not game.show_win_overlay and game.won_triggered
        frame('continue-after-win')
        dead = [[2, 4, 2, 4], [4, 2, 4, 2], [2, 4, 2, 4], [4, 2, 4, 2]]
        assert not game._has_valid_moves(dead)
        frame('legal-move-check')
        dark = game.dark_mode
        key(pygame.K_t)
        assert game.dark_mode != dark
        frame('theme-switch')
        sound = game.sound_enabled
        key(pygame.K_m)
        assert game.sound_enabled != sound
        frame('sound-toggle')
        for _ in range(3):
            key(pygame.K_g)
            assert len(game.board) == game.grid_size
            frame('grid-' + str(game.grid_size))
        persisted = json.loads(save.read_text(encoding='utf-8'))
        assert persisted['best_scores']['4'] == 2048
        assert persisted['grid_size'] == game.grid_size
        frame('persisted-settings-and-score')
        pygame.event.post(pygame.event.Event(pygame.QUIT))
        assert not game._handle_events()
        assert game.sound.enabled == game.sound_enabled
        print(json.dumps({'checks': checks, 'prefix': sys.prefix, 'pygame': pygame.__file__,
                          'entry': str(entry), 'source_sha256': hashlib.sha256(entry.read_bytes()).hexdigest()}))
    finally:
        pygame.quit()


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--entry', type=Path, default=Path(__file__).with_name('2048.py'))
    parser.add_argument('--work-dir', type=Path, default=Path('scratch/2048-audit'))
    parser.add_argument('--native', action='store_true')
    options = parser.parse_args()
    (native_checks if options.native else game_checks)(options.entry.resolve(), options.work_dir.resolve())
