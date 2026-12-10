# Embedded Python runtime

The repository-owned interpreter is CPython **3.13.3** from the Windows embeddable distribution.

- Executable: `core/python313/python.exe`
- Standard library: `core/python313/python313.zip`
- Runtime DLLs and extension modules: `core/python313/`
- Curated base packages: `core/python313/Lib/site-packages/` (`openpyxl 3.1.5`, `et_xmlfile 2.0.0`).

All repository Python entry points are launched through this embedded distribution with `-B` (the base interpreter or the project-local HF venv derived from it). The project does not inspect, select, modify or require the absence of a machine-wide Python installation. If a user has Python, py.exe, Conda, pipx or other environments installed, they are irrelevant to the repository launch path.

`python313._pth` keeps the base runtime isolated. It explicitly enables the embedded standard-library ZIP, the runtime directory, the repository root, the curated `Lib\\site-packages`, and the first-party module directories required by the project's flat imports (`lab/dev1`, `optimization`, `integrations/opencode`, `testing`, `testing/harness`, `tools/model_download`, `tools/project_transfer`). These paths are part of the embedded runtime's deliberate import map: the embeddable interpreter does not automatically add the launched script's directory. It deliberately does **not** import `site`. Environment/user site-packages cannot silently change the base runtime.

The embeddable distribution intentionally omits `venv` and `ensurepip`. The Hugging Face manager creates its own Windows HF environment under the repository's ignored `.venv/hf` directory. It copies the embedded launcher/DLLs, writes a venv-specific `python313._pth` and `pyvenv.cfg`, then bootstraps pip from the official `bootstrap.pypa.io` endpoint. HF packages are installed only inside `.venv/hf`; no machine-wide Python or package installation is inspected or changed.

The base runtime uses `-B`; its `python313._pth` does not import `site`, so automatic site initialization and user-site injection never occur. In this base-runtime mode, `sys.flags.no_user_site` may remain `0`; that flag alone is not a valid isolation test when `site` is not loaded. The TestGate and menu resolver verify `sys.flags.isolated`, `sys.flags.dont_write_bytecode`, and that `site` is absent from `sys.modules`.

The HF venv uses `-I -B`. Its private `python313._pth` explicitly imports `site` to expose only its own `.venv/hf/Lib/site-packages`; `-I` disables user-site and environment-based path injection while retaining the venv packages. The venv also has `include-system-site-packages = false`. The base runtime's `_pth` file remains unchanged. On CPython 3.13.3, the private `_pth` beside the copied DLL determines the initial `sys.base_prefix`; `site.py` subsequently reads `pyvenv.cfg` and sets `sys._home` and `sys.prefix`. The managed `sitecustomize.py` verifies those paths and the base executable, then normalizes `sys.base_prefix` and `sys.base_exec_prefix` before pip or HF CLI starts. It does not add import paths or expose base/system site-packages.

CPython's license is `LICENSE.txt`. Vendored package licence files and metadata are retained in their `*.dist-info` directories.

The developer review exports (`source_*.zip` and `diff.zip`) intentionally exclude the vendored runtime payload, including binaries, the standard-library ZIP, and installed packages. Only `python313._pth` and this document are review sources. This does not affect the runtime files in the repository itself.
