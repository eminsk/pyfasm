import argparse
import ast
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys

ROOT = Path('scratch/snake-audit').resolve()
ENTRY = Path(__file__).with_name('snake.py')
if not ENTRY.exists():
    ENTRY = Path('snake.py').resolve()


def check_game():
    os.environ['SDL_VIDEODRIVER'] = 'dummy'
    os.environ['SDL_AUDIODRIVER'] = 'dummy'
    os.environ['PYGAME_HIDE_SUPPORT_PROMPT'] = '1'
    spec = importlib.util.spec_from_file_location('audited_snake', ENTRY)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    import pygame
    game = module.SnakeGame()
    ROOT.mkdir(parents=True, exist_ok=True)
    game.storage.path = str(ROOT / 'scores.json')
    game.storage.data = {}
    checks = []

    def frame(label):
        game.update(1 / 60)
        game.draw()
        assert pygame.display.get_surface().get_size() == (module.SCREEN_W, module.SCREEN_H)
        checks.append(label)

    def key(value):
        pygame.event.post(pygame.event.Event(pygame.KEYDOWN, key=value))
        game.handle_events()

    try:
        frame('menu')
        assert game.state == game.STATE_MENU
        key(pygame.K_RETURN)
        assert game.state == game.STATE_PLAYING
        head = game.body[0]
        game.food = (head[0] + 1, head[1])
        game._step_logic()
        assert len(game.body) == 5 and game.score > 0
        frame('eat-and-grow')
        key(pygame.K_p)
        assert game.state == game.STATE_PAUSED
        body = list(game.body)
        frame('pause')
        assert game.body == body
        key(pygame.K_RETURN)
        assert game.state == game.STATE_PLAYING
        key(pygame.K_UP)
        game._step_logic()
        assert game.direction == module.UP
        frame('keyboard-turn')
        for _ in range(3):
            key(pygame.K_t)
            frame('theme-' + str(game.theme_idx))
        game.mode_idx = 1
        game.body = [(module.GRID_W - 1, 5), (module.GRID_W - 2, 5)]
        game.direction = module.RIGHT
        game.food = (2, 2)
        game.golden_food = None
        game._step_logic()
        assert game.body[0] == (0, 5)
        frame('portal')
        game.mode_idx = 0
        game.body = [(module.GRID_W - 1, 5), (module.GRID_W - 2, 5)]
        game.direction = module.RIGHT
        game._step_logic()
        assert game.state == game.STATE_GAME_OVER
        frame('wall-game-over')
        saved = json.loads(Path(game.storage.path).read_text(encoding='utf-8'))
        assert max(saved.values()) == game.score
        key(pygame.K_RETURN)
        assert game.state == game.STATE_PLAYING and game.score == 0 and len(game.body) == 4
        frame('restart')
        pygame.event.post(pygame.event.Event(pygame.QUIT))
        game.handle_events()
        assert not game.running
        assert game.sound.sounds
        print(json.dumps({'checks': checks, 'sound_count': len(game.sound.sounds),
                          'prefix': sys.prefix, 'pygame': pygame.__file__, 'entry': str(ENTRY),
                          'source_sha256': hashlib.sha256(ENTRY.read_bytes()).hexdigest()}))
    finally:
        pygame.quit()


def check_native_math():
    from pyfasm import PyFasmCompiler
    ROOT.mkdir(parents=True, exist_ok=True)
    tree = ast.parse(ENTRY.read_text(encoding='utf-8'))
    functions = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name in ('lerp', 'lerp_color')]
    source = 'from typing import Tuple\n' + ast.unparse(ast.Module(body=functions, type_ignores=[]))
    source += '''
def main():
    print(lerp(10.0, 30.0, 0.25))
    print(lerp(-5.0, 15.0, 0.5))
    for t in [-1.0, 0.0, 0.25, 0.5, 1.0, 2.0]:
        rgb = lerp_color((20, 40, 60), (100, 120, 140), t)
        print(rgb[0], rgb[1], rgb[2])
    return 0
if __name__ == '__main__':
    main()
'''
    entry = ROOT / 'original_math.py'
    entry.write_text(source, encoding='utf-8')
    expected = subprocess.run([sys.executable, '-B', str(entry)],
                              capture_output=True, text=True, check=True).stdout
    ok, binary, log = PyFasmCompiler().compile_file(str(entry), strict=True, keep_asm=True)
    assert ok, log
    actual = subprocess.run([binary], capture_output=True, text=True, timeout=15)
    print('CPython:', expected, 'Native:', actual.stdout, 'Exit:', actual.returncode)
    assert actual.returncode == 0
    assert actual.stdout.split() == expected.split()


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description='Validate an unchanged Neon Snake source; test code only, never compiler special cases.')
    parser.add_argument('--entry', type=Path, default=ENTRY)
    parser.add_argument('--work-dir', type=Path, default=ROOT)
    parser.add_argument('--native-math', action='store_true')
    options = parser.parse_args()
    ENTRY = options.entry.resolve()
    ROOT = options.work_dir.resolve()
    if options.native_math:
        check_native_math()
    else:
        check_game()
