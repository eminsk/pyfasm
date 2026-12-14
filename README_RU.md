# PyFASM64: Нативный AOT-компилятор Python в FASM и бандлер проектов (Dual-ABI)

**PyFASM64** (`pyfasm64`, алиас: `pyfasm`) компилирует Python-скрипты, многофайловые пакеты и сторонние библиотеки (`customtkinter`, `numpy`, `pygame`, FastAPI, PyQt/Tkinter) в нативные исполняемые файлы в **трёх явных профилях сборки**: **`--profile compiled-python`** (Dual-ABI SSA/CFG IR + `fasmg` / `AArch64Backend` + CPython/PyPy/No-GIL C-ABI со встроенным загрузчиком `sys.meta_path`), **`--profile pure-fasmg`** (автономные бинарники без внешнего рантайма от `3 КБ`) и **`--profile pure`** (классический бэкенд FASM 1.73 с `--callback-policy`).

> 🌐 **Язык / Language:** [🇬🇧 English](https://github.com/eminsk/pyfasm/blob/main/README.md) | **Русский (Russian Documentation)** | [📘 Веб-портал (EN / RU)](https://eminsk.github.io/pyfasm64.html)

[![PyPI - Version](https://img.shields.io/pypi/v/pyfasm64?style=flat&logo=pypi&logoColor=white)](https://pypi.org/project/pyfasm64/)
[![GitHub Release](https://img.shields.io/github/v/release/eminsk/pyfasm?style=flat&logo=github&logoColor=white&color=blue)](https://github.com/eminsk/pyfasm/releases)
[![PyPI - Downloads](https://img.shields.io/pypi/dm/pyfasm64?style=flat&logo=pypi&logoColor=white)](https://pypi.org/project/pyfasm64/)
[![Python: 3.8-3.16 | No-GIL 3.13t-3.16t | PyPy 3.8-3.12](https://img.shields.io/badge/python-3.8--3.16%20%7C%20No--GIL%203.13t--3.16t%20%7C%20PyPy%203.8--3.12-blue?style=flat&logo=python&logoColor=white)](https://pypi.org/project/pyfasm64/)
[![CI](https://github.com/eminsk/pyfasm/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/eminsk/pyfasm/actions/workflows/ci.yml)
[![Cross-OS CI](https://github.com/eminsk/pyfasm/actions/workflows/ci-cross-os.yml/badge.svg?branch=main)](https://github.com/eminsk/pyfasm/actions/workflows/ci-cross-os.yml)
[![Conda package](https://img.shields.io/conda/vn/m_n_nik/pyfasm64.svg?style=flat&logo=condaforge)](https://anaconda.org/m_n_nik/pyfasm64)
[![Debian Package](https://img.shields.io/github/v/release/eminsk/pyfasm?include_prereleases&label=Debian%20.deb&logo=debian)](https://github.com/eminsk/pyfasm/releases)
[![Targets: Win64 | Linux x64/ARM64 | macOS x64/ARM64/Universal](https://img.shields.io/badge/Targets-Win64%20%7C%20Linux%20x64%2FARM64%20%7C%20macOS%20x64%2FARM64%2FUniversal-purple.svg?style=flat)](https://github.com/eminsk/pyfasm/blob/main/docs/COMPATIBILITY_MATRIX.md)
[![Backend: fasmg + FASM 1.73.36 + AArch64](https://img.shields.io/badge/Backend-fasmg%20%2B%20FASM%201.73.36%20%2B%20AArch64-red.svg?style=flat)](https://github.com/eminsk/pyfasm/blob/main/docs/ARCHITECTURE.md)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg?style=flat)](https://github.com/eminsk/pyfasm/blob/main/LICENSE)

---

## Архитектура компилятора (Dual-ABI IR + `fasmg` + `AArch64Backend`)

```text
Исходный код Python / многопакетный проект (AST + анализ зависимостей package_engine.py)
        │
        ▼  Slotted SSA/CFG IR (ir.py) + Verifier + Оптимизатор (ir_opt.py: CSE, folding, скаляризация)
   ┌────┴────────────────────────────────────────────────────────────────────────┐
   │ --profile pure-fasmg                          --profile compiled-python     │
   ▼  (Без внешнего рантайма)                      ▼  (Полный CPython/PyPy C-ABI)│
PureFasmgBackend                                FasmgPythonBackend / AArch64Backend
 • Win64 PE64 (только kernel32.dll)              • Загрузчик sys.meta_path (без .py site-packages в _runtime)
 • Linux ELF64 (прямые syscalls)                 • Динамический резолвер C-ABI (CPython 3.8–3.16, No-GIL 3.13t–3.16t, PyPy 3.8–3.12)
 • macOS Mach-O64                                • Пошардовая линковка COFF64 -> PE64 + SEH .pdata/.xdata + кэш .obj
 • Строгие trap-проверки overflow(2)/div0(3)     • ELF64 / ARM64 / Mach-O64 / Apple Silicon .app / Universal 0xCAFEBABE
 • Сброс арены при выходе из функции             • Бинарные .pyd/.so, DLL, ассеты, DWARF-4 и source maps
```

Для обратной совместимости со сценариями FASM 1.73 сохранён профиль **`--profile pure`** и **`pyfasm64 bundle`**, включая настраиваемую политику границ **`--callback-policy=terminal|report`** для GUI, потоков и HTTP.

---

## Быстрый старт

### 1. Установка

```bash
uv add pyfasm64
# или глобально:
uv tool install pyfasm64
# или через pip:
pip install pyfasm64
```

Пакет уже включает бинарники и заголовки FASM 1.73 / FASM 2 (`fasmg`: `FASM.EXE`, `fasmg.exe`, `fasm.x64`, `fasmg.x64`, `fasm.darwin`, `include/fasmg/`).

### 2. Компиляция проектов со сторонними библиотеками (по умолчанию `--profile compiled-python`)

```bash
# Проверка синтаксиса, платформы и IR-понижения без сборки
pyfasm64 check ./my_app --strict

# Компиляция проекта, pure-Python пакетов и .pyd/.so расширений в EXE + _runtime
pyfasm64 compile ./my_app -o dist/my_app.exe

# Упаковка в единый запускаемый файл (--onefile) или macOS Apple Silicon бандл (.app)
pyfasm64 compile ./my_app --onefile -o dist/my_app.exe
pyfasm64 compile ./my_app --target macos-arm64 --app-bundle --gui -o dist/MyApp
```

### 3. Автономные бинарники без рантайма (`--profile pure-fasmg`)

```python
# fast_math.py
def floor_mix(n: int) -> int:
    return (-n) // 3 + abs(-19)

def main() -> int:
    acc = 0
    for i in range(1, 100):
        acc += floor_mix(i)
    print(acc)
    return 0

if __name__ == "__main__":
    main()
```

```bash
# Создаёт автономный ~3 КБ исполняемый файл без Python/DLL (Win64 / Linux / macOS)
pyfasm64 compile fast_math.py --profile pure-fasmg --run
pyfasm64 compile fast_math.py --profile pure-fasmg --target linux -o fast_math.elf
```

---

## Интерфейс командной строки (`pyfasm64` / `pyfasm`)

### `pyfasm64 compile <source> [ПАРАМЕТРЫ]`

| Параметр | По умолчанию | Описание |
| :--- | :--- | :--- |
| `<source>` | *обязательный* | Путь к `.py`-файлу или директории проекта |
| `--profile` | `compiled-python` | `compiled-python` (полный Python Dual-ABI IR), `pure-fasmg` (безрантаймовый IR) или `pure` (legacy FASM 1.73; автовыбор для `--target dll`/`myos`, `--export-fasm`, `--callback-policy=report`, `-O`) |
| `-o`, `--output` | `<stem>.<ext>` | Путь к выходному бинарнику (`.exe`, `.dll`, `.elf`, `.macho`, `.bin`) |
| `--target` | `win64` | `win64`, `dll`, `linux`, `linux-arm64`, `macos`, `macos-arm64`, `macos-universal`, `apple`, `myos` |
| `--onefile` | `False` | Собрать `--profile compiled-python` в единый самораспаковывающийся файл |
| `--app-bundle` | `False` | Упаковать сборку `macos` / `macos-arm64` / `macos-universal` в `.app` |
| `--python` | *хост* | Явный путь к целевому интерпретатору Python / No-GIL / PyPy |
| `--no-stdlib` | `False` | Не копировать `Lib`/`DLLs` в `_runtime` при наличии системного Python |
| `--no-compile-packages` | `False` | Не компилировать AOT пакеты из `site-packages` |
| `--callback-policy` | `terminal` | `terminal` (аварийное завершение при ошибке в callback) или `report` (печать в `stderr` + HTTP 500 / безопасный возврат) |
| `--gui` / `--console` | *авто* | Выбор подсистемы GUI (`-w`) или консоли (`-c`) |
| `-O`, `--optimize` | `False` | Peephole-оптимизация для `--profile pure` |
| `--icon` | `None` | Иконка `.ico` для Win64 |
| `--strict` | `False` | Переводить предупреждения в ошибки |
| `--run` | `False` | Запустить собранный бинарник сразу после компиляции |

### Дополнительные команды

* **`pyfasm64 verify [source] [-p PKG] [--self-check] [--python PY] [--profile ...] [--target ...] [--no-run] [--json]`**: Встроенный детектор багов компилятора и сторонних библиотек (аудит volatile-регистров x64/ARM64, структуры PE/ELF/Mach-O, эквивалентности оптимизатора IR и дифференциальная проверка проектов/пакетов в изолированной среде).
* **`pyfasm64 check <source> [--profile ...] [--target ...] [--strict]`**: Проверка синтаксиса (`E1001`), платформы (`E1003`) и понижения в IR (`E2001–E3001`) без сборки.
* **`pyfasm64 emit-asm <source> [--profile ...] [--target ...] [--callback-policy ...] [-o out.asm]`**: Вывод ассемблера (`fasmg` / FASM 1.73 / AArch64 `.s`) для любого профиля.
* **`pyfasm64 bundle <папка_проекта> -o App.exe [--include-runtime] [--include-venv] [--dir-mode]`**: Упаковка CPython/Conda-окружения за нативным FASM-лаунчером с атомарной защищённой onefile-распаковкой.
* **`pyfasm64 clean [path] [--all | --apps | --dry-run]`**: Очистка временных сборок и кэша `%LOCALAPPDATA%\pyfasm` / `obj_cache`.
* **`pyfasm64 docs [--ru] [--open]`**: Открыть документацию в терминале или браузере.

---

## Матрица совместимости, библиотеки и бенчмарки (Windows x64)

### 1. Все 18 рантаймов Python (`--profile compiled-python`, `18/18 passed`)

| Семейство | Проверенные версии (Windows x64) | Особенности C-ABI |
| :--- | :--- | :--- |
| **CPython** | `3.8`, `3.9`, `3.10`, `3.11`, `3.12`, `3.13`, `3.14`, `3.15`, `3.16` | Динамическая таблица символов, `PyObject_Vectorcall` / fallback для 3.8, `PyObject_RichCompare` (`NaN` parity) |
| **Free-Threaded (`No-GIL`)** | `3.13t`, `3.14t`, `3.15t`, `3.16t` | Поиск `python3XXt`, флаг `pyfasm_py_gil_disabled`, потокобезопасный C-ABI |
| **PyPy** | `3.8`, `3.9`, `3.10`, `3.11`, `3.12` | Резервное разрешение `PyPy*`-символов, `PyPyRun_StringFlags`, staging `lib_pypy` |

### 2. Неизменённые сторонние библиотеки (`Python 3.12.16`, `src/` удалён, в `_runtime` нет `site-packages` `.py`)

| Библиотека | Объём компиляции | Инкрементальный кэш и итог |
| :--- | :--- | :--- |
| **`customtkinter 6.0.0`** | `72` модуля, `13` ассетов, `5` DLL (`4` COFF64 шарда) | Сборка `77.42s`, виджеты + тема проверены (`rc=0`) |
| **`numpy 2.5.5`** | `427` модулей, `19` `.pyd`, `241` ассет, `5` DLL (`30` шардов) | Холодная сборка `392.77s` -> тёплая пересборка после правки `main.py`: **`110.41s`** (**~3.56x быстрее**, `31/31` шардов из кэша); SVD/matmul (`rc=0`) |
| **`pygame 2.6.1`** | `600` модулей, `60` `.pyd`, `584` ассета, `16` DLL (`38` шардов) | Сразу переиспользованы `28` общих stdlib-шардов из кэша; графика и шрифты (`rc=0`) |

### 3. Бенчмарки производительности (Windows x64, `CPython 3.15.2`, медиана 5 прогонов)

| Тест | CPython `3.15.2` | `--profile compiled-python` | `--profile pure-fasmg` | Размер (`pure-fasmg`) |
| :--- | :---: | :---: | :---: | :---: |
| **`startup_noop`** | `38.54 мс` | `28.75 мс` | **`4.00 мс`** (~9.6x) | `3 072 Б` |
| **`sum_int_loop`** (5M) | `331.25 мс` | `35.41 мс` (~9.4x) | **`12.70 мс`** (~26.1x) | `3 072 Б` |
| **`sum_float_loop`** (5M) | `250.27 мс` | `42.87 мс` (~5.8x) | **`19.29 мс`** (~13.0x) | `3 072 Б` |
| **`call_loop`** (3M) | `452.98 мс` | `42.93 мс` (~10.6x) | **`18.63 мс`** (~24.3x) | `3 584 Б` |

---

## Тестирование и границы поддержки ОС

* **Верификация на Windows x64:** **`1020 passed, 5 skipped`** (`uv run pytest`: 1 macOS-тест на Windows + 4 теста локальных отсутствующих демо-файлов), включая дифференциальный корпус, SEH `.pdata`/`.xdata`, кэш шардов, 50k тест памяти, 8-поточную нагрузку и встроенный аудит `pyfasm verify`.
* **Linux, Intel macOS и Apple Silicon:** генерация форматов (`ELF64 x64/ARM64`, `Mach-O64`, 16 КБ `macos-arm64` с SHA-256 `LC_CODE_SIGNATURE`, `macos-universal`, `.app`, `DWARF-4`) и живой запуск в CI (`ubuntu-latest`: `Python 3.12`, `No-GIL 3.13t`, `PyPy 3.10`; `macos-15-intel`: `fasmg.darwin` + `Python 3.12`; `macos-15` Apple Silicon: `Python 3.12`, `No-GIL 3.13t`, `.app`, `codesign --verify --strict`) подтверждены в [`.github/workflows/ci-cross-os.yml`](https://github.com/eminsk/pyfasm/blob/main/.github/workflows/ci-cross-os.yml). Оставшиеся границы (физический Linux ARM64 runner, notarization macOS, Universal FAT на двух срезах) описаны в [Матрице совместимости](https://github.com/eminsk/pyfasm/blob/main/docs/COMPATIBILITY_MATRIX.md).

---

## Документация

Подробные руководства доступны на портале [**eminsk.github.io/pyfasm64.html**](https://eminsk.github.io/pyfasm64.html) и в каталоге [`docs/`](https://github.com/eminsk/pyfasm/blob/main/docs/INDEX.md):

* 📘 [Главный хаб документации](https://github.com/eminsk/pyfasm/blob/main/docs/INDEX.md) — Основной индекс и навигация.
* 🚀 [Руководство по началу работы](https://github.com/eminsk/pyfasm/blob/main/docs/GETTING_STARTED.md) — Установка, профили, сборка проектов и DLL.
* ✅ [Матрица совместимости](https://github.com/eminsk/pyfasm/blob/main/docs/COMPATIBILITY_MATRIX.md) — Семантика по профилям, 18 рантаймов, `--callback-policy`, аудит `N01–N04`.
* 📖 [Справочник по языку](https://github.com/eminsk/pyfasm/blob/main/docs/LANGUAGE_REFERENCE.md) — Синтаксис, ООП, дандеры и stdlib.
* ⚙️ [Интерфейс CLI и программный API](https://github.com/eminsk/pyfasm/blob/main/docs/CLI_AND_API.md) — Полный справочник флагов и `PyFasmCompiler`.
* 🔍 [Диагностика и каталог ошибок](https://github.com/eminsk/pyfasm/blob/main/docs/ERRORS.md) — Коды ошибок (`E1001`–`E4002`).
* 🏗️ [Внутреннее устройство и ABI](https://github.com/eminsk/pyfasm/blob/main/docs/ARCHITECTURE.md) — Dual-ABI SSA IR, `fasmg`, линкер `.pdata`/`.xdata` и `AArch64Backend`.
* 🗺️ [План нативного компилятора (RU)](https://github.com/eminsk/pyfasm/blob/main/docs/ROADMAP_NATIVE_RU.md) — Подробный roadmap (`G0–G6`) и ворота качества.
* 🇷🇺 [Полное руководство на русском языке](https://github.com/eminsk/pyfasm/blob/main/docs/GUIDE_RU.md) — Исчерпывающее руководство пользователя.

---

## Сообщество и поддержка

* 🐛 **Сообщения об ошибках и багрепорты:** [GitHub Issues](https://github.com/eminsk/pyfasm/issues)
* 💬 **Обсуждения сообщества:** [GitHub Discussions](https://github.com/eminsk/pyfasm/discussions)
* 🏛️ **Официальная тема на форуме FASM:** [Flat Assembler Board](https://board.flatassembler.net/topic.php?t=24431)
* ☕ **Поддержка разработки (USDT TRC-20):** `TDVbEdnpgNgoAhNcn1EwXxWHiR3RKLit5P` ([Проверить на TronScan](https://tronscan.org/#/address/TDVbEdnpgNgoAhNcn1EwXxWHiR3RKLit5P))

---

## Лицензия

Проект распространяется под открытой лицензией [MIT License](https://github.com/eminsk/pyfasm/blob/main/LICENSE).
