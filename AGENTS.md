# AGENTS.md

Qwen4 Local Lab: Windows-only lab running Qwen4-35B-A3B GGUF via `llama-server`, with benchmarking (Dev1 Lab), quality/optimization tooling, and an OpenCode provider integration. User-facing docs (README, menus) are in Russian.

## Python: embedded runtime only

- All Python runs through `core\python313\python.exe -B`. Never use system Python/pip/py.exe; the project deliberately ignores them.
- The runtime has a `core\python313\python313._pth` that pins `sys.path` (repo root, `lab/dev1`, `optimization`, `integrations/opencode`, `testing`, `testing/harness`, `tools/*`). **`PYTHONPATH` is ignored** — add imports by placing code in those directories or editing the `._pth`.
- HF CLI deps live only in `.venv/hf` (built from embedded Python). `tools/model_download/hf_model.py` manages it.

## Testing

- Full gate: `.\testgate.bat` → runs `testing/testgate.py` (Python suite, then PowerShell Menu SelfTest); logs per run under `tmp/testgate/<timestamp-PID>/`.
- Python suite only: `core\python313\python.exe -B testing\run_tests.py` (discovers all of `testing/tests`).
- Single test module (verified):
  ```powershell
  $env:QWEN_PROJECT_TEMP="$PWD\tmp\tests"; $env:TEMP=$env:QWEN_PROJECT_TEMP; $env:TMP=$env:QWEN_PROJECT_TEMP
  core\python313\python.exe -B -m unittest discover -s testing\tests -p test_<module>.py
  ```
- **New test modules must be added to `CATEGORY_BY_MODULE` in `testing/run_tests.py`** (`unit`/`integration`/`entrypoint`), or the whole suite fails before running anything (exit 2).
- Temp must stay inside `tmp/`: `run_tests.py` raises if `QWEN_PROJECT_TEMP` points outside the repo `tmp/`.
- The suite never loads the model or GPU; real inference acceptance is a separate manual Pilot run.

## Encoding conventions (.editorconfig — do not disturb)

- `.ps1`/`.psm1`/`.psd1`: UTF-8 **with BOM**, CRLF.
- `.bat`/`.cmd`: UTF-8, CRLF.
- `.py`/`.json`/`.md`: UTF-8, LF.
- `core/python313/**`: untouched.

## Runtime gotchas

- Ports: `18082` = protected production server, `18083` = lab server. Never run two matrices/benchmarks/inferences concurrently; check protected ports before a live Dev1 run.
- Kill only processes the project owns (saved handle / Job Object); never kill by process name or a PID from an old log.
- `data/` is gitignored runtime state (secrets, state, logs, `data/dev1/` runs, plans, host.json). Never commit it; `data/secrets/` never leaves the machine.
- Historical baselines and finished run results are immutable — new results go to new run directories; `optimization/baselines/*` is not rewritten. Experiments must not silently change `config/qwen4.psd1`; profile switches are explicit operator decisions with backup + diff.
- `tmp/*` is gitignored; `tmp/AGENTS.md` is intentionally kept tracked.
- Backend switching (LM Studio ↔ upstream llama.cpp b13145) is done via the menu; after a backend change, re-run the capability probe and rebuild the plan.

## OpenCode integration

- `integrations/opencode/`: `opencode_provider.py` (provider `qwen4-abl`), `sync_opencode.py` (sync/check config), `verify_opencode.py` (live server check + chat). `verify-chat` performs real inference — do not run it in parallel with a matrix or other inference.
- Menu-registered Python entrypoints are smoke-tested with `--help` by the suite; keep them importable and argument-parsable standalone.