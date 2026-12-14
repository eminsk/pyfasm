# План развития нативного PyFASM после 2.6.0

Базовая версия: **2.6.0, 13 декабря 2026 года**. Предыдущий релиз: **2.5.0**.
План отделяет реализованное от запланированного. Задача считается завершённой
после проверки результата, а не после добавления обработчика AST или генерации ASM.
История реализации: [ROADMAP_RU.md](ROADMAP_RU.md). ABI: [ARCHITECTURE.md](ARCHITECTURE.md).

## 1. Цель продукта

Получать из поддерживаемого Python исходный ассемблерный код и самостоятельную
нативную программу с проверяемой семантикой, понятными ошибками и переносимостью.
Основной путь: Python → анализ → промежуточное представление → ASM → объектный
файл/линкер либо прямой формат → исполняемый файл. Поддерживать экспорт ASM.

- Windows: PE64 `.exe`, позднее проверенные `.dll`.
- Linux: ELF64 executable, позднее shared libraries.
- macOS: Mach-O executable и `.app` для GUI, позднее `.dylib`.

Расширение `.exe` относится к Windows; на Linux и macOS другие форматы.
Первая обязательная матрица — x86-64 на трёх ОС. Нативный macOS ARM64 — отдельный
обязательный этап цели современного macOS. Генератор x86-64 и существующий FASM
нельзя считать ARM64 backend; для него потребуется отдельный emitter и assembler.
Windows/Linux ARM64 идут после достижения качества основной матрицы.

Для поддержки как сверхлёгких нативных программ, так и любых библиотек экосистемы
Python (`customtkinter`, `pygame`, `numpy` и бинарных `.pyd`/`.so` расширений),
компилятор разделяет два явных профиля сборки поверх единого SSA/CFG IR:

- **`--pure` (без `libpython`)**: самостоятельные бинарники (десятки/сотни КБ)
  на unboxed скалярах/SIMD и модулях `fasm-modern-sdk` (`ui_fluent`, `net_https`,
  `json_fast`, `data_structures`), без внешней CPython DLL в процессе.
- **`--compiled-python` (модель Nuitka на FASM)**: весь Python-код проекта и
  pure-Python библиотек компилируется фронтендом PyFASM в машинный код x86-64 FASM
  поверх CPython C-ABI (`python3xx.dll`/`libpython`); в готовом приложении нет `.py`
  исходников проекта и нет `python.exe`, а `.pyd`/`.so` расширения загружаются нативно
  в одном процессе. Горячие функции остаются unboxed и оборачиваются `PyCFunction_NewEx`.
- **Отдельный режим совместимости (`bundle --include-runtime`)**: упаковка готового
  CPython-дерева остаётся запасным packaging-режимом и не засчитывается за
  компиляцию `--pure` или `--compiled-python`. Никакого скрытого fallback между
  профилями при неподдерживаемой операции быть не должно.

## 2. Что получено между 2.5.0 и 2.6.0

| Область | Изменение в 2.6.0 | Подтверждение и граница |
| --- | --- | --- |
| Диагностика | E3001/E3003 для неразрешённых символов и неподдерживаемых атрибутов; E1001 для нарушений областей видимости и управления | `test_unsupported_native_operations.py`, `test_python_scope_validation.py`; полный аудит заглушек ещё открыт |
| Вызовы | Проверка binding E3004, keyword-only, порядок receiver/аргументов, фиксация косвенной функции, defaults в момент определения | `test_call_binding_errors.py`, `test_call_evaluation_order.py`, `test_keyword_only_calls.py`, `test_default_lifetime.py`; общий variadic binder не реализован |
| Исключения | Проверяемый статус через вызовы, typed handlers, повторный raise, сообщения, поддерживаемые объекты и scalar args | `test_native_exception_propagation.py`, `test_native_typed_exceptions.py`, `test_exception_objects.py`, `test_exception_scalar_args.py`; особенно расширен Windows runtime |
| Cleanup | finally на ошибках/return/break/continue; with, обратный порядок выхода, поддерживаемое подавление и замена ошибки | `test_finally_control_transfers.py`, `test_with_cleanup.py`, `test_with_exception_values.py`; traceback и suspension через защищённые кадры ограничены |
| Генераторы | Проверка ошибок шага и materialization, различение exhaustion/ошибки, преобразование escaped StopIteration | `test_generator_exceptions.py`; полноценные send/throw/close и все protected suspension сценарии не заявлены |
| Активная ошибка | Наследование контекста при вызове/helper bare raise, восстановление, изоляция потоков через Windows TLS | `test_active_exception_context.py`; перенос этого контракта на POSIX ещё требуется |
| Callbacks | Проверка map/filter/reduce, границ GUI/thread/HTTP и list repr | `test_reduce_exceptions.py`, `test_runtime_format_callback_errors.py`; portable GUI dispatcher проверен генерацией, это не доказательство запуска GUI на каждой ОС |
| Файлы | Unicode CreateFileW, ограниченные объекты ошибок open с errno/filename | `test_file_exception_objects.py`; Windows, ограниченные text modes и отображения ошибок |
| Контейнеры | Checked list.pop, типизированная сортировка поддерживаемых значений, порядок reverse и copy semantics | `test_list_pop_index.py`, `test_sort_contract.py`; key callbacks, общий mixed list и пользовательские сравнения открыты |
| Реальные приложения | Аудиты исходных Snake/2048/Tetris, runtime-сценарии и отдельные нативные функции | `VALIDATION_SNAKE_RU.md`, `VALIDATION_2048_RU.md`, `VALIDATION_TETRIS_RU.md`; это не полная нативная сборка всех игр |

Последний baseline перед этим рабочим пакетом был зафиксирован на Windows x64
с CPython 3.15 free-threaded. После изменений baseline, wheel/sdist и
target-OS smoke должны быть заново записаны для конкретного commit; старые
числа тестов не используются как release claim. Ни один free-threaded host не
доказывает безопасность общей памяти в генерируемой многопоточной программе.

## 3. Исходное состояние платформ

| Цель | Есть сейчас | Что необходимо доказать |
| --- | --- | --- |
| Windows x86-64 | PE64, основной объём новых runtime-проверок, runtime bundle | Исправление известных CI-сбоев, память/ABI, долгие запуски, чистая установка |
| Linux x86-64 | ELF64 emitter, syscall runtime, общие x64 helpers | Исполнение собственных ELF, parity ошибок/объектов/TLS/I/O, native GUI |
| macOS x86-64 | Mach-O emitter (`__PAGEZERO`, W^X `__TEXT`/`__DATA`/`__LINKEDIT`, `LC_BUILD_VERSION`, `LC_UNIXTHREAD`), Darwin runtime | Базовая загрузка, `codesign --verify --strict` и CI `Apple macOS Mach-O x86_64` подтверждены на `macos-15-intel` (`2.6.0`); впереди расширение parity ошибок/TLS/GUI и переход на `fasmg`/`.o` линковку |
| macOS ARM64 | Отдельного backend в текущей реализации нет | Emitter (на базе `fasmg`/CALM), ABI, runtime, native execution и установка |

С релизом `2.6.0` для x86-64 Mach-O устранены отсутствие `__PAGEZERO`, общий RWX-сегмент и ошибка `codesign` (добавлен `__LINKEDIT`, `org 0x400000`, 16 КБ выравнивание и `rb 32` header pad); выполнение на `macos-15-intel` подтверждено тестами `test_project_imports.py`, `test_bundler.py` и `test_execution.py`.
Тест Windows PE через Wine на Linux не заменяет запуск ELF. Генерация Mach-O
на Windows не заменяет запуск на macOS. Все skips публикуются с причиной.

## 4. Правила работы и приёмки

Для каждой задачи: минимальный исходник → ожидаемая семантика выбранного CPython
→ реализация → дифференциальный тест → запуск целевого бинарника → документация.
Сравнивать stdout/stderr, exit status, тип и payload исключения, порядок
побочных эффектов, изменения файлов и контейнеров; учитывать документированные
различия ОС и версии Python. Тесты правильности запускать с оптимизациями и без.

В матрице хранить operation, signature, типы, target OS/arch, native/runtime/unsupported,
ограничения, тест и результат реального исполнения. Статусы: спроектировано,
реализовано, проверено генерацией, проверено исполнением, готово к выпуску.
Нельзя отмечать целую библиотеку как поддержанную по одному работающему методу.

Новая функциональность не принимается с тихим нулём/no-op, случайной трактовкой
указателя как числа или подавлением исключения. Неподдерживаемый случай получает
исходную позицию и понятную границу поддержки; временное ограничение явно отражается
в матрице. Не скрывать падения обязательных тестов через continue-on-error.

## 5. Этап G0 — достоверная основа и CI, P0

Зависимости: нет. Результат: известно, каким текущим возможностям можно доверять.

- [x] G0.1 Составить operation/target матрицу из кода, тестов и известных ограничений; связать старые N01–N04 с задачами ниже ([COMPATIBILITY_MATRIX.md](COMPATIBILITY_MATRIX.md)).
- [x] G0.2 Воспроизвести прежние CI-падения: Python 3.8/Unicode и version-sensitive tests; подтверждена матрица `18/18` (`CPython 3.8–3.16`, `No-GIL 3.13t–3.16t`, `PyPy 3.8–3.12`) и Unicode/NUL корпус.
- [x] G0.3 Разделить обязательную release-матрицу и экспериментальные
  CPython/PyPy/free-threaded комбинации. Версию host Python отделить от target
  language semantics.
- [x] G0.4 Добавить общий runner: source → CPython → `--profile compiled-python` / `--profile pure-fasmg` → сравнение (`tests/test_differential_corpus.py` и `pyfasm verify` проверены на Windows x64 и в `.github/workflows/ci-cross-os.yml` / `.github/workflows/experimental-hosts.yml` на Linux x64, macOS x86_64 и macOS ARM64).
- [x] G0.5 Инвентаризировать fallback/stub и library adapters (`N01–N04` в [COMPATIBILITY_MATRIX.md](COMPATIBILITY_MATRIX.md)); исправлены `PyObject_RichCompare` (`nan == nan`), целочисленные/IEEE-754 границы `pure-fasmg` и паритет CLI `check`/`compile`/`emit-asm`.
- [x] G0.6 Согласовать README, metadata, recipe и docs с проверяемым subset;
  убрать claims universal/zero-overhead/полного Python. Target-OS run и
  artifact qualification остаются отдельными gates.

Приёмка: обязательный CI зелёный для заявленного subset, причины skips известны,
check/compile/emit-asm одинаково отклоняют неподдерживаемую семантику. По каждой
заявленной ОС есть журнал запуска собственного бинарника из установленного wheel.

## 6. Этап G1 — значения, IR и память, P0

Зависимости: G0; до широкого расширения динамической семантики.

- [x] G1.1 Зафиксировать RFC native semantics ([COMPATIBILITY_MATRIX.md](COMPATIBILITY_MATRIX.md)): `--compiled-python` использует полную семантику объектов и int выбранного CPython/PyPy через C-ABI; `--pure-fasmg` выделен в явный `checked int64` режим (с trap `exit 2` на переполнении и `exit 3` на делении на ноль) вместо скрытого wraparound.
- [x] G1.2 Ввести двойное представление значений (dual value model по опыту Nuitka): unboxed типы (`Int64`, `Float64`, `Bool`) + общий `PyObj` (`PyObject *` с `NEW_REF`/`BORROWED` ownership через C-ABI) без угадывания типа по диапазону указателя.
- [x] G1.3 Ввести SSA/CFG IR (`src/pyfasm/ir.py`, slotted `@dataclass(slots=True)`) с basic blocks, source spans, calls, `Box`/`Unbox`, status/error edges, cleanup, suspend/resume и структурным verifier типов/переходов/ownership до кодогенерации.
- [x] G1.4 Перенести основные конструкции языка в `ir.py` + `fasmg_backend.py`:
  1) `try`/`except`/`finally`/`raise`/`raise ... from`/`with`/`try*` (`except*`) в CFG IR (`PyErr_Fetch`/`PyErr_Restore` в `--compiled-python` и status-edges в `--pure-fasmg`);
  2) `class` (наследование через `type`/MRO, `super()`, дескрипторы, `@property`, dataclasses, dunder-методы), PEP 695 дженерики и `type X = ...`, замыкания (`PyCell`/env), обёртки реального `types.FunctionType` с `/`, `*args`, `**kwargs`, `__defaults__`, `__doc__`;
  3) генераторы (`yield`, `yield from`, `send`/`throw`/`close`) и `async`/`await` корутины (`PyFasmGenerator` / `PyFasmCoroutine` state-machine frames). Проверено исполнением на Windows x64 для 18 рантаймов (`CPython 3.8–3.16`, `No-GIL 3.13t–3.16t`, `PyPy 3.8–3.12`).
- [x] G1.5 Ownership модель: в `--compiled-python` выполняется `Py_IncRef`/`Py_DecRef` cleanup на нормальных и unwind/error рёбрах CFG (`50 000`-итерационный тест памяти подтверждает нулевую утечку refcount и стабильный RSS; проверено на `numpy`/`pygame`/`customtkinter`); в `--pure-fasmg` используется bounded arena allocator (`exit 4`) с function-scoped сбросом watermark `[pure_arena_used]`.
- [x] G1.6 Проверять OOM, границы arena-выделения (`exit 4`), переполнение `int64` (`exit 2`), деление на ноль (`exit 3`) и последовательный Win64 4 KB stack guard-page probe (`emit_stack_probe_sub`) для фреймов `>= 4096` байт.
- [x] G1.7 Заморозить добавление новых AST-адаптеров библиотек в старый `codegen_x64.py` и `runtime_win64*.py`; CLI `check`/`compile`/`emit-asm` поддерживают `--profile compiled-python|pure-fasmg|pure` с единой диагностикой (`E1001`–`E3001`).

Приёмка: mixed values и aliases сохраняют семантику; signed boundaries, Unicode,
embedded NUL и циклы имеют определённое поведение. После warm-up память в долгом
цикле создания/удаления объектов выходит на стабильный уровень; учтены RSS, allocator
cache и число живых объектов. Ошибки IR обнаруживаются до ассемблера.

## 7. Этап G2 — контракты платформ и форматы, P0/P1

Зависимости: G0, RFC G1; базовые smoke-проверки вести параллельно G1.

- [x] G2.1 Перевести backend с FASM 1 на модульный `fasmg` (`src/pyfasm/fasmg_backend.py`, `src/pyfasm/pure_fasmg_backend.py`, `src/pyfasm/native_linker.py`) с разделением Win64 / System V / Apple FFI и динамической таблицей C-ABI (`pyapi_resolve_table` с `PyPy*` fallback и compatibility shims):
  - Windows `PE64` (включая многошардную сборку `MS64 COFF` через `link_coff64_objects_to_pe64` для `> 1200` функций) проверен нативным исполнением;
  - POSIX `ELF64` (`linux`) и `Mach-O 64` (`macos`, встроенный `src/pyfasm/bin/fasmg.darwin`) с `dlopen(libpython)` проверены структурно и нативным исполнением на `ubuntu-latest` и `macos-15-intel` в CI.
- [~] G2.2 Разделить OS services и общую семантику: `pure_fasmg_backend.py` разделяет `VirtualAlloc`/`WriteFile`/`ExitProcess` (Win64), прямые syscalls (Linux) и `libSystem.B.dylib` (macOS).
- [x] G2.3 Windows: PE sections, `.reloc`, импорты, последовательный 4 KB stack probe и **SEH `.pdata`/`.xdata` unwind-таблицы (`DataDirectory[3]` + отсортированные `RUNTIME_FUNCTION`)** реализованы в `native_linker.py` и проверены нативным исполнением.
- [x] G2.4 Linux: ELF64 load segments, `PT_INTERP`, `PT_DYNAMIC`, импорты `libdl.so.2`/`libc.so.6` и `.o` релокации проверены структурно, ассемблированием (`fasmg.x64`) и живым исполнением на `ubuntu-latest` CI (`Python 3.12`, `No-GIL 3.13t`, `PyPy 3.10`).
- [x] G2.5 macOS x86-64: Mach-O 16 КБ-выровненные сегменты (`__PAGEZERO`, `__TEXT`, `__DATA`, `__LINKEDIT`), `LC_BUILD_VERSION` и `libSystem.B.dylib` импорты генерируются через `fasmg.darwin` и подтверждены живым запуском на `macos-15-intel` CI.
- [x] G2.6 Явно разделить host/target OS и arch в `ProjectCompiler`, `FasmgPythonBackend`, `AArch64Backend` и `PureFasmgBackend`, не смешивая генерацию cross-target бинарников с их нативным выполнением.

Приёмка: аргументы 0–20, int/float/смешанные параметры, nested calls, recursion,
callee-saved и callbacks проходят реальные ABI probes на трёх ОС. PE/ELF/Mach-O
проверены системными инспекторами, разделение writable/executable памяти доказано.

## 8. Этап G3 — одинаковая семантика runtime, P1

Зависимости: G1 и G2; перенос по одному механизму с общим corpus.

- [x] G3.1 Развести error/cleanup ABI между профилями: `--compiled-python` использует `PyErr_Fetch`/`PyErr_Restore`/`PyErr_Print` и `PyRun_StringFlags` / `PyPyRun_StringFlags`; `--pure-fasmg` использует status-edges и явные exit-коды (`2` overflow, `3` div0, `4` OOM); `--profile pure` поддерживает `--callback-policy=terminal|report`.
- [x] G3.2 Добавить traceback с Python source locations (`_PyTraceback_Add`, корректные `co_filename`/`co_firstlineno`), cause/context и `raise ... from` в `--compiled-python`.
- [x] G3.3 Завершить генераторы и корутины в `--compiled-python`: protected state через `yield`/`await`, `send`/`throw`/`close`, `GeneratorExit`, `yield from` и очистка состояния.
- [x] G3.4 Завершить call binder в `--compiled-python`: реальный `types.FunctionType`, позиционные `/`, `*args`/`**kwargs`, defaults/kwdefaults, `TypeError` и bound methods (`_pyfasm_ensure_method`).
- [x] G3.5 Проверить числовые операции: точный Python floor-div `//` и `%`, `INT64_MIN // -1` (`exit 2`), `INT64_MIN % -1 == 0`, IEEE-754 `NaN` (`PyObject_RichCompare` + `ScalarCmp`), `inf`/`-inf`/`-0.0`, intrinsics (`abs`/`min`/`max`/`int`/`float`/`bool`/`**`), Unicode/NUL, mutation during iteration, `sorted(key=err)`.
- [x] G3.6 Проверить file semantics: text/bytes, `encoding` (`utf-8`, `cp1251`), `newline`, `pathlib`, read/write и корректный `FileNotFoundError.errno` в дифференциальном корпусе `--profile compiled-python`.
- [x] G3.7 Зафиксировать политику каждого foreign callback ([COMPATIBILITY_MATRIX.md](COMPATIBILITY_MATRIX.md)) и добавить `--callback-policy=terminal|report` для GUI (`_pyfasm_invoke_cb`), потоков (`_pyfasm_checked_thread_start`) и HTTP (`szHttp500Resp`), проверенные нативно на Win64 и структурно для POSIX.

Приёмка: единый дифференциальный corpus проходит на каждой заявленной ОС;
отдельно проверены комбинации исключения + callback + cleanup + generator + thread.
Остаточные ограничения перечислены по операциям, а не скрыты в runtime.

## 9. Этап G4 — проекты, протоколы и библиотеки, P1/P2

Зависимости: G0 для project discovery; G1/G3 для динамических протоколов.

- [x] G4.1 Единая логика project graph в `package_engine.py` и `project_compiler.py`: поиск пакетов/модулей, плоские/`src`/namespace-пакеты, относительные и циклические импорты, `ImportError` вместо `AttributeError` при отсутствии субмодуля и `__file__` / `pkgutil.get_data`.
- [x] G4.2 `pyproject.toml` `[tool.pyfasm]` (`extra_search_paths`, `implicit_imports`, `data_dirs`), entry module / `package.__main__`, ресурсы и статический анализ без исполнения пользовательского кода.
- [x] G4.3 Descriptors/MRO/properties, `getattr`/`setattr`, замыкания, декораторы, PEP 695 generic classes, `async`/`await` и dataclasses в едином `--compiled-python` runtime.
- [~] G4.4 Общие сценарии реальных проектов (`pathlib`, `collections`, GUI/game/ML стеки) поддержаны в `--compiled-python`; расширение `--pure-fasmg` stdlib остаётся инкрементальным по сценариям.
- [x] G4.5 Заменены ограничивающие адаптеры универсальным движком библиотек (`src/pyfasm/package_engine.py` + `src/pyfasm/project_compiler.py`):
  1) **Граф модулей → IR & `sys.meta_path` Loader**: компиляция графа `.py` проекта и pure-Python `site-packages` в таблицу модулей (`PyModule_New` + встроенный FASM Finder/Loader в `sys.meta_path`) без исходников пакетов и проекта в `_runtime`;
  2) **Сборщик расширений, DLL и ресурсов (`EXTENSION_BINARY` + `DATA_AND_DLLS`)**: обнаружение `.pyd`/`.so`, DLL-зависимостей и ассетов (`customtkinter`, `pygame`, `numpy`, `tcl`/`tk`), standalone `onedir`, `--onefile` и `.app`;
  3) **`--profile pure-fasmg`**: отдельный безрантаймовый профиль для checked-int64/float64 программ.
- [x] G4.6 Сквозная проверка неизменённых приложений `customtkinter` (`6.0.0`, `72` модуля, `13` ассетов, `5` DLL), `numpy` (`2.5.5`, `427` модулей, `19` `.pyd`, `241` ассет, `5` DLL) и `pygame` (`2.6.1`, `600` модулей, `60` `.pyd`, `584` ассета, `16` DLL) через `--profile compiled-python` на Windows x64 с удалением `src/` и проверкой отсутствия `site-packages` в `_runtime` (все 3 завершились с `rc=0` и точным выводом). Отдельно: перенос и приёмка реальных приложений на Linux/macOS Runners остаются открытым требованием релизной матрицы для POSIX.

Приёмка: несколько неизменённых проектов работают из другого cwd на чистой системе
после удаления build-путей. Для `--pure` приёмка проверяет отсутствие `libpython`
в процессе; для `--compiled-python` проверяет отсутствие `python.exe` и `.py`-исходников
приложения/pure-Python пакетов, корректный запуск встроенных FASM-модулей и `.pyd`/`.so`
расширений; `bundle --include-runtime` проверяется отдельно. Имя приложения не влияет
на правила компиляции.

## 10. Этап G5 — ARM64 и доставка macOS, P1 после x86-64 основы

Зависимости: G1 IR, G2 platform contracts, общий corpus G3.

- [~] G5.1 Target descriptor и кодогенератор AArch64 (`src/pyfasm/aarch64_backend.py`: регистры X0–X30/V0–V31, SysV/Darwin ARM64 calling convention, `sys.meta_path` Finder/Loader, `_runtime` path resolution, `Py_FinalizeEx`, `PyObject_RichCompare` + `cmp32_imm`, `linux-arm64` ELF64 `EM_AARCH64` и `macos-arm64` Mach-O). Живое исполнение `macos-arm64` прошло на `macos-15` в CI; `linux-arm64` проверен структурно (ожидает выделенного Linux ARM64 runner).
- [x] G5.2 Runtime/TLS/atomics и FFI для Apple ARM64, multi-module `_pyfasm_mod_entries` и `.app` packaging реализованы в `aarch64_backend.py` и подтверждены живым исполнением на `macos-15` Apple Silicon CI (`Python 3.12`, `No-GIL 3.13t`, `codesign --verify --strict`).
- [~] G5.3 Mach-O ARM64 16 КБ-выровненный генератор (`CPU_TYPE_ARM64`) с SHA-256 `LC_CODE_SIGNATURE` (ad-hoc linker-signed), GUI `.app` / `Info.plist` / `Resources` packager; воспроизводимый запуск и notarization требуют физического ARM64 macOS runner.
- [~] G5.4 Генератор Universal fat Mach-O (`0xCAFEBABE`, `x86_64 + arm64`) реализован и структурно проверен; правило раздельной верификации обоих срезов перед релизом сохраняется.

Приёмка: общий семантический corpus и реальные приложения исполняются на Apple
Silicon без трансляции. Если этап не завершён, публичная поддержка macOS явно x86-64.

## 11. Этап G6 — оптимизация и инструменты, P2

Зависимости: проверяемая IR и семантическая база.

- [x] G6.1 Оптимизатор IR (`src/pyfasm/ir_opt.py`): constant folding, algebraic strength reductions (`0+x`, `1*x`, `x/pow2`, `x**2 -> x*x`), local SSA CSE (с побитовой идентификацией `-0.0`/`NaN`), copy propagation, DCE, box/unbox scalarization и compaction слотов с дифференциальной проверкой.
- [x] G6.2 Регистровое распределение и спилл-слоты в `fasmg_backend.py` / `pure_fasmg_backend.py`, Win64 4 KB guard-page probing, SEH `.pdata`/`.xdata` unwind, пошардовая линковка `MS64 COFF` через `native_linker.py` с библиотечно-ориентированным шардированием и персистентный инкрементальный кэш объектных шардов (`PYFASM_OBJ_CACHE`, `cached` повторные сборки).
- [x] G6.3 Python-to-ASM `.pyfasm.map.json` source maps, живые traceback-фреймы CPython (`_PyTraceback_Add`) на Windows x64 и генерация **DWARF-4** секций (`.debug_line`, `.debug_info`, `.debug_abbrev`, `.debug_str`) для ELF64/ARM64/Mach-O (`test_tracebacks_source_map_and_dwarf_sections`).
- [x] G6.4 Benchmarks (Windows x64, CPython `3.15.2`, медиана 5 прогонов + warmup):
  - `startup_noop`: CPython `36.30 мс` vs `compiled-python` `28.71 мс` (`32 256 B`) vs `pure-fasmg` `3.59 мс` (`2 560 B`);
  - `sum_int_loop`: CPython `336.37 мс` vs `compiled-python` `35.20 мс` (`9.6x`) vs `pure-fasmg` `12.32 мс` (`27.3x`, `3 072 B`);
  - `sum_float_loop`: CPython `257.65 мс` vs `compiled-python` `42.90 мс` (`6.0x`) vs `pure-fasmg` `19.14 мс` (`13.5x`, `3 072 B`);
  - `call_loop`: CPython `470.70 мс` vs `compiled-python` `43.13 мс` (`10.9x`) vs `pure-fasmg` `18.21 мс` (`25.8x`, `3 072 B`).
  Примечание: замер RSS/compile-time на Linux и macOS runners и публикация кросс-платформенного отчёта остаются отдельной задачей.

Приёмка: ускорение подтверждается измерениями; оптимизированная программа сохраняет
поведение. Debugger связывает ошибку с исходной Python-строкой. Ухудшения
производительности объясняются и проходят согласованный бюджет регрессий.

## 12. Постоянный барьер качества и выпуск

- [x] Дифференциальный и граничный корпус (`tests/test_differential_corpus.py`: CPython vs `compiled-python` vs `pure-fasmg`, overflow/div0, Unicode/NUL/encodings/generators/`sorted`) на Windows x64; кросс-ОС CI workflow в [`.github/workflows/ci-cross-os.yml`](../.github/workflows/ci-cross-os.yml).
- [x] Проверка памяти и стабильности: `50 000` итераций в `--profile compiled-python` (нулевая дельта `sys.getrefcount` и ограниченный RSS) + function-scoped watermark сброс арены в `--profile pure-fasmg`.
- [x] Native threads и No-GIL: многопоточный стресс-тест (`8` потоков в `compiled-python`) и проверка на Windows x64 с `CPython 3.13t–3.16t` No-GIL.
- [x] Проверка содержимого пакета, версий, встроенных ассемблеров (`FASM.EXE`/`fasm.x64`/`fasm.darwin`/`fasmg.exe`/`fasmg.x64`) и изолированного импорта (`test_isolated_package_bundle_and_import`); чистая установка wheel в Linux/macOS CI контролируется через workflows.
- [~] Gate release workflows: локальные проверки зелёные, прогон `.github/workflows/ci-cross-os.yml` и подпись/provenance релиза проверяются при запуске в GitHub Actions.
- [x] Changelog, [`COMPATIBILITY_MATRIX.md`](COMPATIBILITY_MATRIX.md), [`ARCHITECTURE.md`](ARCHITECTURE.md) и `README` отражают актуальную архитектуру, границы поддержки ОС и результаты проверок.

Параллельная ветка совместимой упаковки: атомарный extraction cache и concurrent
first launch, native dependency collectors, runtime onedir, Conda collector,
затем Linux/macOS collectors. Эти работы полезны пользователям, но не заменяют
нативные milestones G1–G5.

## 13. Актуальное состояние и оставшиеся контрольные точки

После релиза `2.6.0` завершена и верифицирована на Windows x64 полная модульная Dual-ABI архитектура на базе `ir.py`, `ir_opt.py`, `fasmg_backend.py`, `native_linker.py`, `aarch64_backend.py`, `pure_fasmg_backend.py`, `package_engine.py`, `project_compiler.py` и `runtime_callback_checks.py` (см. [COMPATIBILITY_MATRIX.md](COMPATIBILITY_MATRIX.md)):

| Область | Реализованное состояние | Оставшаяся граница приёмки |
| --- | --- | --- |
| CPython/PyPy/No-GIL 18-рантайм матрица | `--profile compiled-python` проверен нативным исполнением на Windows x64 для всех 18 рантаймов (`CPython 3.8–3.16`, `No-GIL 3.13t–3.16t`, `PyPy 3.8–3.12`), плюс Linux CI (`3.12`, `3.13t`, `PyPy 3.10`) и macOS CI (`x64 3.12`, `ARM64 3.12/3.13t`) | Полноразмерный GUI/ML интеграционный прогон `customtkinter`/`numpy`/`pygame` на Linux/macOS CI |
| Крупные проекты, PE64 unwind и инкрементальный кэш | Многошардная сборка `COFF64 -> PE64` (`native_linker.py`) с `.pdata`/`.xdata` SEH unwind, библиотечным шардированием и кэшем `.obj` (`PYFASM_OBJ_CACHE`) | Регулярный CI-мониторинг тёплого кэша и RSS на POSIX |
| `--profile pure-fasmg`, CLI и callback policy | Standalone PE64/ELF64/Mach-O64 (Python `//`/`%`, `INT64_MIN // -1`, IEEE-754 `NaN`/`inf`/`-0.0`, intrinsics, сброс арены), CLI по умолчанию использует `--profile compiled-python` (с автовыбором `pure` для `--target dll`/`myos`), `--callback-policy=terminal\|report` | Вывод legacy `codegen_x64.py` после полной миграции legacy Win32 GUI/HTTP |
| Cross-OS & Apple Silicon AArch64 | `ELF64` x64 (`ubuntu-latest` CI), `Mach-O64` x64 через `fasmg.darwin` (`macos-15-intel` CI), `macos-arm64` + `.app` + `codesign` (`macos-15` ARM64 CI), `linux-arm64` & `macos-universal` & DWARF-4 (структурно) | Физический `linux-arm64` CI runner, Apple Developer ID notarization, host-прогон `macos-universal` |

Связь со старым планом: N01/N02 → G0/G3; N03/N04 → G1/G3; P01–P04 → G4;
A01 → G1/G2; A02/A03 → G3/G4; A04 → G4.5; Q01–Q04 → раздел 12; R01–R05
сохраняются параллельной веткой упаковки. Частично выполненные задачи не обнуляются,
но их широкие формулировки не считаются закрытыми по одному подмножеству.
