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

Нативной программе может требоваться собственный runtime PyFASM для объектов,
памяти и исключений. Это совместимо с компиляцией в машинный код. Упаковка CPython
остаётся отдельным режимом совместимости и не доказывает качество нативного backend.
Никакого незаметного перехода из native в CPython при неподдерживаемой операции.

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
| macOS x86-64 | Mach-O emitter, Darwin runtime, общий x64 код | Валидность загрузки и защиты памяти, исполнение, ABI, подпись, GUI |
| macOS ARM64 | Отдельного backend в текущей реализации нет | Emitter, toolchain, ABI, runtime, native execution и установка |

Существующий macOS header генерирует x86-64 Mach-O вручную, с LC_UNIXTHREAD и
общим RWX-сегментом. Это конкретный участок аудита загрузчика и защиты памяти;
не считать такой формат пригодным для всех заявленных macOS без проверки.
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

- [ ] G0.1 Составить operation/target матрицу из кода, тестов и известных ограничений; связать старые N01–N04 с задачами ниже.
- [ ] G0.2 Воспроизвести прежние CI-падения: Python 3.8/Unicode и
  version-sensitive tests. Исправить либо сохранить отдельную experimental
  маркировку; не выдавать install range за release qualification.
- [x] G0.3 Разделить обязательную release-матрицу и экспериментальные
  CPython/PyPy/free-threaded комбинации. Версию host Python отделить от target
  language semantics.
- [ ] G0.4 Добавить общий runner: source → CPython → native target → сравнение. Linux исполняет ELF, macOS — Mach-O, Windows — PE; Wine остаётся дополнительной проверкой.
- [ ] G0.5 Инвентаризировать fallback/stub и library adapters: reachable операция либо реализована, либо отвергается; добавить регрессии для найденных ложных успехов.
- [x] G0.6 Согласовать README, metadata, recipe и docs с проверяемым subset;
  убрать claims universal/zero-overhead/полного Python. Target-OS run и
  artifact qualification остаются отдельными gates.

Приёмка: обязательный CI зелёный для заявленного subset, причины skips известны,
check/compile/emit-asm одинаково отклоняют неподдерживаемую семантику. По каждой
заявленной ОС есть журнал запуска собственного бинарника из установленного wheel.

## 6. Этап G1 — значения, IR и память, P0

Зависимости: G0; до широкого расширения динамической семантики.

- [ ] G1.1 Зафиксировать RFC native semantics: Python int/bool/float/str/bytes/None, identity, equality, mutability и annotations. Решить Python arbitrary-precision int либо отдельный явный checked-int64 режим; не допускать незаметного wraparound Python int.
- [ ] G1.2 Ввести общее представление динамического значения и type descriptors; перестать угадывать тип по диапазону указателя. Начать с mixed list и exception args, сохраняя специализированные быстрые пути.
- [ ] G1.3 Ввести IR с basic blocks, source spans, calls, status/error edges, cleanup и suspend/resume. Добавить verifier типов, переходов и stack/ownership контрактов.
- [ ] G1.4 Мигрировать вертикально: числа/ветвления → вызовы → контейнеры → исключения. На каждом шаге сравнивать старый и новый пути; весь codegen сразу не переписывать.
- [ ] G1.5 Выбрать ownership модель: refcount с cycle collector либо tracing GC. Описать roots, aliases, closures, generators, callbacks и FFI; добавить освобождение объектов и TLS вместо process-lifetime heap.
- [ ] G1.6 Проверять OOM, размеры allocation и переполнение length*item_size; аварийный путь не должен обращаться к случайной памяти или пытаться бесконечно аллоцировать ошибку.

Приёмка: mixed values и aliases сохраняют семантику; signed boundaries, Unicode,
embedded NUL и циклы имеют определённое поведение. После warm-up память в долгом
цикле создания/удаления объектов выходит на стабильный уровень; учтены RSS, allocator
cache и число живых объектов. Ошибки IR обнаруживаются до ассемблера.

## 7. Этап G2 — контракты платформ и форматы, P0/P1

Зависимости: G0, RFC G1; базовые smoke-проверки вести параллельно G1.

- [ ] G2.1 Отделить внутренний generated ABI от Win64/System V/Apple FFI; явно описать registers, stack alignment, shadow space, varargs, SIMD, callbacks и unwind. Переносить ABI адаптерами.
- [ ] G2.2 Разделить OS services и общую семантику: allocation, TLS, threads, file/path, stdout/stderr, time, sockets, process и last-error.
- [ ] G2.3 Windows: проверить PE sections/permissions, relocations, ASLR/NX, import tables, stack walking и unwind metadata; generated error ABI не выдавать за Windows SEH.
- [ ] G2.4 Linux: проверить ELF loader contract, section/segment permissions, relocations/PIE, libc/системный ABI и минимальную поддерживаемую систему. Выбрать стабильные границы syscall/runtime.
- [ ] G2.5 macOS x86-64: проверить Mach-O load commands, W^X, dyld/libSystem границы, deployment target, codesign; выбрать и обосновать прямой emitter либо assembler+system linker.
- [ ] G2.6 Явно разделить host/target OS и arch; неподдержанный cross build диагностировать до генерации. Результат cross build принимать только после запуска на целевой ОС.

Приёмка: аргументы 0–20, int/float/смешанные параметры, nested calls, recursion,
callee-saved и callbacks проходят реальные ABI probes на трёх ОС. PE/ELF/Mach-O
проверены системными инспекторами, разделение writable/executable памяти доказано.

## 8. Этап G3 — одинаковая семантика runtime, P1

Зависимости: G1 и G2; перенос по одному механизму с общим corpus.

- [ ] G3.1 Перенести checked errors, scalar/object payload, active context и thread isolation с Windows на Linux/macOS через OS abstraction.
- [ ] G3.2 Добавить traceback с Python source locations, cause/context и raise-from; затем пользовательские классы исключений и произвольные args на общей value model.
- [ ] G3.3 Завершить генераторы: protected state через yield, send/throw/close, GeneratorExit, yield-from и гарантированный cleanup. Проверить повторный вход и исчерпание.
- [ ] G3.4 Завершить call binder: *args/**kwargs, dynamic unpacking, bound/callable objects и TypeError с соблюдением порядка вычисления. Общий binder для builtin/library adapters.
- [ ] G3.5 Проверить числовые операции, overflow, // и %, NaN/inf/-0.0, Unicode/slices, dict/set hashing и equality, mutation during iteration, sort key/reverse/custom comparison и partial failures.
- [ ] G3.6 Реализовать file semantics: bytes/text, encoding/errors/newline, path protocol, read/write/close failures и отображение OS ошибок.
- [ ] G3.7 Зафиксировать политику каждого foreign callback; добавить настраиваемые GUI/thread/HTTP recovery hooks вместо одной общей terminal-политики там, где требуется Python-совместимость.

Приёмка: единый дифференциальный corpus проходит на каждой заявленной ОС;
отдельно проверены комбинации исключения + callback + cleanup + generator + thread.
Остаточные ограничения перечислены по операциям, а не скрыты в runtime.

## 9. Этап G4 — проекты, протоколы и библиотеки, P1/P2

Зависимости: G0 для project discovery; G1/G3 для динамических протоколов.

- [ ] G4.1 Единая ProjectConfig для check/compile/bundle: interpreter, import roots, flat/src/namespace packages, relative/circular imports, module initialization и __file__.
- [ ] G4.2 pyproject configuration, entry module/package.__main__, ресурсы, deterministic resolution и диагностируемая неоднозначность. Статический поиск не исполняет пользовательский код.
- [ ] G4.3 Descriptors/MRO/properties, getattr/setattr, closures, decorators и dataclasses на общей object model; async/await отдельным RFC после корректного suspend/cleanup.
- [ ] G4.4 Общие blockers реальных проектов: pathlib, deque/collections, array, resource paths, forwarding и затем необходимые GUI/game API. Приоритет определяется повторяемыми пользовательскими сценариями.
- [ ] G4.5 Native stdlib/API расширять по сигнатурам. Для C extensions отдельное решение: documented native adapter, FFI либо явный hybrid CPython mode с его ABI/GIL ограничениями.
- [ ] G4.6 Snake/2048/Tetris повторно проверять без изменения оригиналов: source hash, native compilation, реальные сценарии render/input/audio/save и результаты на каждой целевой ОС.

Приёмка: несколько неизменённых проектов работают из другого cwd и после удаления
build-путей. Для native acceptance в процессе нет вложенного CPython; runtime bundle
проверяется своим набором. Имя приложения не влияет на правила компиляции.

## 10. Этап G5 — ARM64 и доставка macOS, P1 после x86-64 основы

Зависимости: G1 IR, G2 platform contracts, общий corpus G3.

- [ ] G5.1 Target descriptor AArch64, registers, calling convention, instruction selection и assembler/linker toolchain; сохранить выдачу читаемого ASM.
- [ ] G5.2 Runtime/TLS/atomics и FFI для Apple ARM64, object lifetime и cross-thread callbacks; проверка на реальном ARM64 runner.
- [ ] G5.3 Mach-O ARM64, GUI .app/Info.plist/resources, deployment target, codesign; воспроизводимый процесс notarization для распространяемых приложений.
- [ ] G5.4 Universal binary только из двух независимо проверенных срезов; Rosetta execution учитывать отдельно от native ARM64.

Приёмка: общий семантический corpus и реальные приложения исполняются на Apple
Silicon без трансляции. Если этап не завершён, публичная поддержка macOS явно x86-64.

## 11. Этап G6 — оптимизация и инструменты, P2

Зависимости: проверяемая IR и семантическая база.

- [ ] G6.1 IR constant folding, DCE, specialization и inlining только с сохранением exceptions/side effects; differential checks O0/O2. Проверка assembly peephole passes на flags и ABI.
- [ ] G6.2 Регистровое распределение и spill correctness, измерение stack usage и compile time; инкрементальная сборка с cache key по inputs/config/toolchain.
- [ ] G6.3 Python-to-ASM source map, symbol names, stack traces и debug info: PE/PDB-compatible путь либо явно выбранная альтернатива, DWARF для ELF/Mach-O.
- [ ] G6.4 Benchmarks: startup, throughput, RSS, размер, время сборки; CPython и PyFASM на одинаковых задачах/входах, несколько повторов и разброс результатов.

Приёмка: ускорение подтверждается измерениями; оптимизированная программа сохраняет
поведение. Debugger связывает ошибку с исходной Python-строкой. Ухудшения
производительности объясняются и проходят согласованный бюджет регрессий.

## 12. Постоянный барьер качества и выпуск

- [ ] Дифференциальные, property-based и генерируемые программы в границах subset; сохранять seed и минимизировать каждый найденный сбой. Не допускать зависания без timeout.
- [ ] Проверка памяти и UB подходящими инструментами для generated code; ASan для доступных C helpers сам по себе не проверяет весь ASM. Долгие нагрузки и принудительные allocation/I/O failures.
- [ ] Native threads: data races, atomics и shared containers; заявление No-GIL принимать только с определённой моделью потоковой безопасности.
- [ ] Изолированная установка wheel/sdist и запуск на чистых системах без build environment; package contents, licenses, dependency manifest и checksums.
- [ ] Gate release workflows обязательными проверками конкретного commit SHA;
  `publish.yml` запускается вручную для уже созданного `v*` tag и проверяет
  успешные `CI` и `conda-publish` runs. Публикация только согласованных
  version/tag/artifacts; ошибка CI не должна оставлять стабильный релиз с
  недоказанным обещанием качества.
- [ ] Changelog описывает конечное поведение и ограничения, а не устаревшие промежуточные запреты; platform test report прилагается к релизу.
- [ ] Подписанные артефакты/provenance по доступной инфраструктуре, воспроизводимость на одинаковом toolchain и инструкция воспроизведения сборки.

Параллельная ветка совместимой упаковки: атомарный extraction cache и concurrent
first launch, native dependency collectors, runtime onedir, Conda collector,
затем Linux/macOS collectors. Эти работы полезны пользователям, но не заменяют
нативные milestones G1–G5.

## 13. Ближайшая очередь и контрольные точки

| Порядок | Рабочий пакет | Что должно остаться после выполнения |
| --- | --- | --- |
| 1 | G0.1–G0.4 | Матрица возможностей, воспроизведения прежних CI-сбоев, runner native PE/ELF/Mach-O |
| 2 | G0.5–G0.6 | Реестр stub/fallback, регрессии ложного успеха, согласованные публичные обещания |
| 3 | G1.1/G1.3 и базовые G2 probes | Принятый RFC value/IR/ABI, вертикальный пример на трёх ОС |
| 4 | G1.2/G1.5/G1.6 | Общие значения и управляемая память с измерением lifetime/OOM |
| 5 | G2 → G3.1 → остальной G3 | Одинаковые проверенные ошибки, вызовы и cleanup на x86-64 Windows/Linux/macOS |
| 6 | G4 вместе с G5 | Реальные проекты и нативный Apple Silicon на общей архитектуре |
| 7 | G6 и release qualification | Измеряемая оптимизация, debug experience и воспроизводимый выпуск |

Первая контрольная точка — доверенный ограниченный subset x86-64 на трёх ОС.
Вторая — единая object/runtime семантика и длительная работа без неограниченного
роста памяти. Третья — неизменённые реальные приложения и macOS ARM64.
Назначать номера релизов и сроки после оценки задач и первых CI-измерений,
а не объявлять достижение профессионального качества по числу тестов.

Связь со старым планом: N01/N02 → G0/G3; N03/N04 → G1/G3; P01–P04 → G4;
A01 → G1/G2; A02/A03 → G3/G4; A04 → G4.5; Q01–Q04 → раздел 12; R01–R05
сохраняются параллельной веткой упаковки. Частично выполненные задачи не обнуляются,
но их широкие формулировки не считаются закрытыми по одному подмножеству.
