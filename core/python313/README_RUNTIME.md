# Embedded Python runtime

This directory is intentionally tracked as part of the repository so the normal Windows workflow does not depend on a machine-wide Python installation or Internet access. The native .pyd modules and the actual python313.zip must be checked into ordinary Git, not stored as LFS pointers, so the repository download ZIP is runnable without Git.

- CPython: **3.13.3**, Windows embeddable distribution supplied as `python313_2.zip`.
- Source archive SHA-256: `838e8cd2a8abf38325f659c67ae37bc201f150f4e1f5b58c9ff95978032bc4aa`.
- `python.exe` SHA-256: `d87063e5597f257004c731b66c59c56c91038861c6877b1a3dca6b8c4e919125`.
- `python313.dll` SHA-256: `69fd86ea29370697c203f7e12830084f920f490766a8e3045af52c036a9ad529`.
- Vendored dependencies: `openpyxl 3.1.5`, `et_xmlfile 2.0.0`.

`python313._pth` explicitly enables only the embedded standard-library ZIP, the runtime directory and `Lib\site-packages`, and deliberately does **not** import `site`. Environment/user site-packages therefore cannot silently change the repository runtime.

`core/python313/venv/` is an intentional vendored part of the Python standard library. The Windows embeddable distribution omits this package, so it is kept in the repository to make `venv` available to the isolated HF Python derived from the embedded runtime. The HF environment itself is created separately under `.venv/hf`; that generated environment is not this source module. Keep `core/python313/venv/` tracked and do not add it to ignore rules.

CPython's license is `LICENSE.txt`. Vendored package licence files and metadata are retained in their `*.dist-info` directories.
