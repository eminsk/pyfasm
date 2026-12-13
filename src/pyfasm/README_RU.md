# PyFASM64: Компилятор Python в FASM x86_64 (проверяемое подмножество)

Для оригинальных установленных GUI и научных библиотек на Windows x64:
`pyfasm64 bundle ПРОЕКТ --include-runtime --python ПУТЬ_К_PYTHON`.
Этот дополнительный режим включает CPython и пакеты с загрузчиком FASM.
Нативный `compile` поддерживает подмножество Python и API библиотек.
Подробнее: [сборка с runtime и ограничения](docs/RUNTIME.md).
Задачи и критерии готовности: [план развития совместимости](docs/ROADMAP_RU.md).

> 🌐 **Язык / Language:** [🇬🇧 English](https://github.com/eminsk/pyfasm/blob/main/README.md) | **Русский (Russian Documentation)**

[![PyPI - Version](https://img.shields.io/pypi/v/pyfasm64?style=flat&logo=pypi&logoColor=white)](https://pypi.org/project/pyfasm64/)
[![GitHub Release](https://img.shields.io/github/v/release/eminsk/pyfasm?style=flat&logo=github&logoColor=white&color=blue)](https://github.com/eminsk/pyfasm/releases)
[![PyPI - Downloads](https://img.shields.io/pypi/dm/pyfasm64?style=flat&logo=pypi&logoColor=white)](https://pypi.org/project/pyfasm64/)
[![Python versions: 3.8 - 3.15](https://img.shields.io/badge/python-3.8%20%7C%203.9%20%7C%203.10%20%7C%203.11%20%7C%203.12%20%7C%203.13%20%7C%203.14%20%7C%203.15-blue?style=flat&logo=python&logoColor=white)](https://pypi.org/project/pyfasm64/)
[![CI](https://github.com/eminsk/pyfasm/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/eminsk/pyfasm/actions/workflows/ci.yml)
[![Conda package](https://img.shields.io/conda/vn/m_n_nik/pyfasm64.svg?style=flat&logo=condaforge)](https://anaconda.org/m_n_nik/pyfasm64)
[![Debian Package](https://img.shields.io/github/v/release/eminsk/pyfasm?include_prereleases&label=Debian%20.deb&logo=debian)](https://github.com/eminsk/pyfasm/releases)
[![Область проверки: CPython 3.12 / 3.15](https://img.shields.io/badge/Область--проверки-CPython%203.12%20%2F%203.15-blue.svg?style=flat)](https://python.org)
[![Targets: Windows | Linux | macOS x86_64](https://img.shields.io/badge/Targets-Windows%20%7C%20Linux%20%7C%20macOS%20x86__64-purple.svg?style=flat)]()
[![Backend: Flat Assembler x64](https://img.shields.io/badge/Backend-FASM%20x64%20v1.73.36-red.svg?style=flat)](https://flatassembler.net)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg?style=flat)](https://github.com/eminsk/pyfasm/blob/main/LICENSE)

---

**PyFASM64** (пакет: `pyfasm64`, алиас: `pyfasm`) — нативный компилятор
проверяемого подмножества Python. Он генерирует код **x86_64 Flat Assembler
(FASM)** и умеет собирать многофайловые проекты. Нативная компиляция отделена
от дополнительного режима Windows CPython runtime bundle; неподдержанные
конструкции получают диагностику и не подменяются тихим fallback.

```
Исходный код Python (проверяемое подмножество)
        │
        ▼ (Синтаксический анализ AST и вывод типов)
Семантическое промежуточное представление
        │
        ▼ (Выбор целевой платформы: Windows / Linux / macOS)
Чистый x86_64 ассемблер FASM (без libc и без VM)
        │
        ▼ (Встроенный ассемблер FASM Modern SDK)
Автономный нативный бинарник (.exe / .elf / .macho / .dll)
```

---

## Выбранные возможности нативного backend

* **Архитектура следующего поколения**:
   * Компиляция поддерживаемого подмножества напрямую из AST в x86_64 с диагностикой ошибок.
* **Учет версии Python**:
  * Псевдонимы типов PEP 695 (`type Vector = list[int]`) и обобщенные функции/классы (`def f[T](x: T):`, `class Box[T]:`).
   * Выбранные native paths для `math.sumprod(p, q)`, `itertools.batched(seq, n)`
     и `os.cpu_count()`; у каждой сигнатуры есть собственные тесты и ограничения.
  * Сворачивание условий версии во время компиляции: конструкции вида `sys.version_info >= (3, 14)` разрешаются на этапе сборки, исключая мертвые ветки кода.
* **Динамическое определение версии установленного Python**:
   * Компилятор определяет хостовое окружение и генерирует поддерживаемые константы версии и платформы.
* **Красивое отображение документации в терминале**:
  * Встроенный терминальный рендер `pyfasm docs` с выровненными таблицами псевдографики, рамками блоков кода и форматированием.
* **Расширенные флаги командной строки**:
  * Добавлены флаги `--gui` / `-w` (подсистема Win32 GUI без консольного окна), `--console` / `-c` (консольная подсистема), `--python-version` / `--py-ver`, `--optimize` / `-O` и `--verbose` / `-v`.
* **Набор современных примеров**:
   * Примеры демонстрируют отдельные проверенные сценарии ООП, GUI, REST и версионных ветвей; это не гарантия всей библиотеки.
* **Полная история изменений**: доступна в файле [CHANGELOG.md](https://github.com/eminsk/pyfasm/blob/main/CHANGELOG.md).

---

## Что нового в v0.1.14: Интеграция с FASM Modern SDK

Начиная с версии **v0.1.14**, PyFASM64 включает в себя и глубоко интегрирует **FASM Modern SDK** (`fasm-modern-sdk v1.73.36` и `fasmg v0.0.26`):

1. **Автономный компилятор и заголовочные файлы**:
   - Официальные wheel-пакеты содержат все необходимые бинарники компилятора FASM (`FASM.EXE`, `fasmg.exe`, `fasm.x64`, `fasm.darwin`, `fasm`) и стандартные include-файлы Win64/Win32 (`win64a.inc`, `win32a.inc`).
   - Настройка переменной `INCLUDE` не требуется.
2. **Модули Modern SDK**:
   - `ui_fluent.inc`: Стилизация темной темы Fluent UI, owner-drawn элементы и скругленные карточки.
    - `json_fast.inc`: Нативные helpers для JSON.
    - `net_https.inc`: Нативные helpers для WinINet/POSIX sockets HTTPS/TLS.
   - `data_structures.inc`: Динамические массивы, строковые буферы и хэш-таблицы.
   - `syntax_color.inc`: Токенизация и подсветка синтаксиса в реальном времени.
3. **Движок Unicode и UTF-8 / UTF-16LE**:
   - Встроенная нативная конвертация (`_pyfasm_utf8_to_wide`), исключающая кракозябры в элементах интерфейса.
   - Защита от коллизий элементов GUI: повторное использование дескрипторов окон.
4. **Встроенная интерактивная документация**:
   - Просмотр документации на английском: `pyfasm docs`
   - Просмотр документации на русском: `pyfasm docs --ru`
   - Открытие документации в браузере: `pyfasm docs --open`

---

## Быстрый старт

### 1. Установка

```bash
# Рекомендуемый способ с помощью uv:
uv add pyfasm64

# Либо через стандартный pip:
pip install pyfasm64
```

### 2. Компиляция за 5 секунд

Создайте файл `hello.py`:

```python
def main() -> int:
    name: str = "Мир"
    print(f"Привет, {name}! Скомпилировано с помощью PyFASM64.")
    return 0
```

Скомпилируйте и запустите нативный бинарник размером 2.5 КБ:

```bash
uv run pyfasm64 compile hello.py --run
```

---

## Интерфейс командной строки (`pyfasm64` / `pyfasm`)

Доступны обе команды (`pyfasm64` и `pyfasm`), обладающие полностью идентичным синтаксисом:

### `pyfasm64 compile`

```bash
pyfasm64 compile <source> [ПАРАМЕТРЫ]
```

| Параметр | Флаг | По умолчанию | Описание |
| :--- | :--- | :--- | :--- |
| `<source>` | | *обязательный* | Путь к файлу `.py` или папке проекта |
| `--output` | `-o` | `<stem>.<ext>` | Путь к выходному файлу (`.exe`, `.dll`, `.elf`, `.macho`) |
| `--target` | | `win64` | Целевая платформа: `win64`, `dll`, `linux`, `macos` |
| `--gui` | `-w`, `--windowed` | *авто* | Оконная подсистема Win32 GUI (без консольного окна) |
| `--console` | `-c` | *авто* | Консольная подсистема со стандартными потоками ввода/вывода |
| `--python-version`| `--py-ver` | *версия хоста* | Целевая версия Python (например, `3.14`, `3.15`) |
| `--optimize` | `-O` | `False` | Включить peephole-оптимизацию ассемблерного кода |
| `--verbose` | `-v` | `False` | Подробный вывод сообщений процесса сборки |
| `--run` | | `False` | Автоматически запустить бинарник сразу после сборки |
| `--icon` | | `None` | Путь к `.ico` для встраивания иконки в PE-ресурсы (`.rsrc`) |
| `--strict` | | `False` | Переводить предупреждения в ошибки; неразрешённые символы отклоняются и без этого флага |
| `--export-fasm` | `-f` | `None` | Экспортировать автономную папку FASM со скриптами сборки |
| `--no-asm` | | `False` | Удалять промежуточные ассемблерные файлы после сборки |

### Дополнительные команды

* **`pyfasm64 check <source> [--strict]`**: Проверка синтаксиса, типов и совместимости без генерации машинного кода.
* **`pyfasm64 emit-asm <source> [-o out.asm]`**: Генерация читаемого x86-64 FASM ассемблерного кода в терминал или файл.
* **`pyfasm64 bundle <папка_проекта> -o App.exe`**: Упаковка многофайлового проекта в единый запускаемый нативный файл.
* **`pyfasm64 clean [--apps | --all]`**: Очистка временных файлов сборки и глобальных кэшей.
* **`pyfasm64 docs [--ru] [--open]`**: Интерактивный просмотр документации в консоли или браузере.

---

## Поддерживаемая экосистема и возможности

| Область | Поддерживаемые библиотеки | Нативная реализация |
| :--- | :--- | :--- |
| **Графический интерфейс** | `tkinter`, `customtkinter`, `PyQt5`, `PyQt6`, `flet` | Нативные Win32 GDI элементы, темная тема Fluent, динамическая разметка, маршрутизация сообщений ввода |
| **2D-игры** | Выбранные API `pygame` (`display`, `event`, `draw`, `Rect`, `Clock`, `font`) | Target-specific graphics adapter |
| **Веб и REST API** | `fastapi`, `uvicorn` (`@app.get`, `@app.post`, обработка JSON) | Высокопроизводительный сервер HTTP/1.1 на Winsock2, встроенный парсер RFC-8259 JSON |
| **Версионные возможности** | Выбранные `TypeAlias`, generic syntax, `sumprod`, `batched`, `cpu_count` | Разрешение условий на этапе сборки и target-specific adapters |
| **Экспериментальные native threads** | `spawn_thread`, `wait_thread`, `atomic_add`, `atomic_sub` | Target-specific adapters; это не универсальная гарантия No-GIL и thread safety |
| **Объектно-ориентированное**| `class`, `super()`, `@property`, `@staticmethod`, `@classmethod` | Таблицы виртуальных методов, идентификаторы классов, отраженные дандеры (`__radd__` и др.) |
| **Память и буферы** | `alloc_memory`, `free_memory`, `buf[i]` | Прямое выделение страниц ОС (`VirtualAlloc` / `sys_mmap`), индексация по сырым указателям |

---

## Цели и границы проверки платформ

| Архитектурный аспект | Windows x86-64 | Linux x86-64 | Apple macOS x86-64 |
| :--- | :--- | :--- | :--- |
| **Формат файла** | PE32+ (PE64) Console / GUI / DLL | Исполняемый ELF64 (Тип 3) | Mach-O 64 (`MH_MAGIC_64`) |
| **Соглашение о вызовах** | Microsoft x64 ABI (Shadow Space) | System V AMD64 ABI | System V AMD64 ABI |
| **Системный интерфейс** | Win32 API (`kernel32.dll`, `user32.dll`) | Прямые сисколы ядра Linux | Прямые сисколы Darwin BSD |
| **Проверка релиза** | Обязательный нативный suite Windows | Conda native differential smoke | Conda smoke на Intel runner |

Эти строки описывают форматы целей, а не универсальную переносимость.
В release workflow ELF64 и x86_64 Mach-O действительно запускаются на
соответствующих x86_64 ОС. Apple ARM64 и universal binary не заявляются.

---

## Производительность

Сравнительные claims по производительности пока не входят в контракт
релиза. Перед публикацией benchmark нужно запускать на том же исходнике,
интерпретаторе, ОС и параметрах compiler.

---

## Тестирование и верификация

Обязательные release-проверки намеренно уже заявленного диапазона:

```bash
uv run pytest
```

* **Обязательный host suite**: Windows x64 CPython 3.15.
* **Native target smoke**: установленный через Conda пакет на Linux x86_64 и
  Intel macOS x86_64, с запуском ELF64/Mach-O и сравнением с CPython.
* **Экспериментальные hosts**: CPython 3.8/3.12, free-threaded и PyPy
  запускаются только вручную до устранения их failures и различий платформ.
* Успешная генерация ASM без запуска целевого бинарника не считается
  release qualification.

---

## Документация

Подробные руководства по языку, архитектуре и CLI находятся в каталоге [`docs/`](https://github.com/eminsk/pyfasm/blob/main/docs/INDEX.md):

* 📘 [Главный хаб документации](https://github.com/eminsk/pyfasm/blob/main/docs/INDEX.md) — Основной индекс и навигация.
* 🚀 [Руководство по началу работы](https://github.com/eminsk/pyfasm/blob/main/docs/GETTING_STARTED.md) — Установка, сборка и структура проектов.
* 📖 [Справочник по языку](https://github.com/eminsk/pyfasm/blob/main/docs/LANGUAGE_REFERENCE.md) — Синтаксис, типы и поддерживаемая стандартная библиотека.
* ⚙️ [Интерфейс CLI и программный API](https://github.com/eminsk/pyfasm/blob/main/docs/CLI_AND_API.md) — Полный справочник параметров и вызовов.
* 🔍 [Диагностика и каталог ошибок](https://github.com/eminsk/pyfasm/blob/main/docs/ERRORS.md) — Коды ошибок компилятора (`E1001`–`E4002`) и способы исправления.
* 🏗️ [Внутреннее устройство и ABI](https://github.com/eminsk/pyfasm/blob/main/docs/ARCHITECTURE.md) — Генерация FASM, структуры памяти и соглашения вызовов.
* 🇷🇺 [Полное руководство на русском языке](https://github.com/eminsk/pyfasm/blob/main/docs/GUIDE_RU.md) — Исчерпывающее руководство на русском языке.

---

## Сообщество и поддержка

* 🐛 **Сообщения об ошибках и багрепорты:** [GitHub Issues](https://github.com/eminsk/pyfasm/issues)
* 💬 **Обсуждения сообщества:** [GitHub Discussions](https://github.com/eminsk/pyfasm/discussions)
* 🏛️ **Официальная тема на форуме FASM:** [Flat Assembler Board](https://board.flatassembler.net/topic.php?t=24431)
* ☕ **Поддержка разработки (USDT TRC-20):** `TDVbEdnpgNgoAhNcn1EwXxWHiR3RKLit5P` ([Проверить на TronScan](https://tronscan.org/#/address/TDVbEdnpgNgoAhNcn1EwXxWHiR3RKLit5P))

---

## Лицензия

Проект распространяется под открытой лицензией [MIT License](https://github.com/eminsk/pyfasm/blob/main/LICENSE).
