# Windows runtime bundles

`compile` translates the supported Python subset to native FASM. Its library
adapters implement selected APIs. To use the original installed libraries:

```powershell
pyfasm64 bundle C:\proekts\0030 --entry main229.py --include-runtime --python C:\path\to\venv\Scripts\python.exe -o solver.exe
```

The result contains a FASM launcher, project sources/resources, Windows x64
CPython, its standard library, Tcl/Tk, and all packages installed in the selected
environment. Native extensions, DLLs, package data, Qt plugins and distribution
metadata are retained. The application runs with CPython semantics; dependencies
are not translated into pure assembly. No Python installation or package download
is required at launch. Add `--console` to retain console diagnostics.

Without `--python`, the nearest project `.venv` or `venv` is selected, falling
back to the interpreter running PyFASM. Missing mandatory imports in the entry
script stop the build. This check does not execute the application or prove that
every optional/dynamic import is available. Install application dependencies into
the selected environment before building.

## Scope and limitations

- Build host and runtime must be Windows x64 CPython. Conda runtime layouts,
  PyPy, cross compilation and runtime bundles for Linux/macOS are rejected.
  Installing PyFASM through Conda is separate from packaging a Conda runtime.
- `--include-runtime` requires single-file mode and replaces `--include-venv`.
  A copied venv alone can still depend on its original base Python installation.
- All installed packages are included to retain dynamic dependencies. Use a
  dedicated environment to control size; GUI/scientific stacks can exceed 300 MB.
- Path-only editable installs are collected from their source paths. Arbitrary
  editable import hooks and absolute paths embedded in packages are not relocated;
  install ordinary wheels for those dependencies.
- Drivers, external programs, OS services and machine-specific configuration are
  not supplied automatically. Redistribution licenses remain applicable.
- Windows single-file launchers use Unicode paths. Runtime bundles preserve
  Unicode, empty and quoted command-line arguments and application exit status.
  Concurrent first extraction of the same build is not yet guaranteed.
- Project sources remain inside the appended ZIP archive; bundling is not source
  protection. The manifest `pyfasm-runtime.json` lists bundled distributions.

## Проверка реального проекта

Для `main229.py` нужны **CustomTkinter, NumPy и Matplotlib**, включая TkAgg и
Tcl/Tk. Для калькулятора `main.py` дополнительно нужен **PyQt6**, для
`domino.py` — **Pygame**. Передайте через `--python` окружение, где установлены
эти зависимости. Исходный проект и его окружение при сборке не изменяются.

Режим сохраняет поведение оригинальных библиотек с помощью вложенного CPython.
Нативный `compile` поддерживает ограниченное подмножество API. Например,
`min/max` с `key`, `default` или `**kwargs` отклоняются с `E3002`, поскольку
нативная реализация пока не поддерживает эти аргументы.
