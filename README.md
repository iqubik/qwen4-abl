# Qwen4 Local Lab

Локальный рабочий набор для управления `llama-server` с Qwen4 Abliterated, диагностики, API smoke-тестов, фиксированной 128K-приёмки, экспериментов с KV cache, Dev1 Lab и интеграции с OpenCode.

Главная точка входа — **`qwen4-menu.bat`** в корне. Остальные исполняемые компоненты разложены по назначению; runtime-файлы, логи, результаты прогонов и секреты хранятся отдельно от исходников.

## Быстрый старт и замена старой плоской папки

Это полный новый layout, а не overlay-патч. ZIP не удаляет старые файлы при распаковке поверх существующей папки, поэтому заменяйте дерево целиком.

1. В старом меню остановите матрицу, если она ещё работает, затем остановите управляемый Qwen4 server. Не переносите папку с активным сервером: старый процесс иначе останется без нового PID/state tracking.
2. Переименуйте старую папку проекта в резервную, например `qwen4-abl-backup`.
3. Распакуйте архив в родительский каталог так, чтобы новая папка проекта снова называлась `qwen4-abl`.
4. Если хотите сохранить старый API key, скопируйте его из резервной папки в `data/secrets/api-key.txt`. Иначе новый ключ будет создан автоматически при старте.
5. Требуется Windows 10/11, Windows PowerShell 5.1 или PowerShell 7. Для Python-инструментов нужен Python 3.10+.
6. Проверьте пути и параметры в `config/qwen4.psd1`:
   - каталог установленного CUDA backend LM Studio;
   - каталог GGUF и имена двух shard-файлов;
   - CUDA vendor directory;
   - host, port и параметры запуска.
7. Запустите `qwen4-menu.bat`.
8. В меню сначала выполните `Проверка backend / GGUF`, затем запустите сервер и проверьте его статус, диагностику и API smoke test.

При первом запуске сервер создаёт API-ключ в `data/secrets/api-key.txt`, если `UseApiKey = $true`. Сам ключ в этот исходный архив не включён. После запуска сервера используйте меню OpenCode → `sync`, чтобы рабочий коннектор зарегистрировал актуальный model ID и context window.

## Корень проекта

В корне находятся четыре файла:

- `README.md` — документация и карта проекта;
- `qwen4-menu.bat` — Windows launcher;
- `testgate.bat` — единый локальный TestGate;
- `.gitignore` — правила исключения секретов, runtime-данных и экспортов.

Рабочая папка может быть Git-репозиторием. `.git` не включается в source ZIP. Сборка `diff.zip` требует Git и запускается только из корня репозитория; сборка source ZIP от Git не зависит.

## Структура

```text
qwen4-abl/
├── README.md
├── qwen4-menu.bat
├── testgate.bat
├── diff.zip                    # генерируемый diff-экспорт; игнорируется Git
├── source_YYYYMMDD-HHMMSS.zip  # генерируемый source-экспорт; игнорируется Git
├── .gitignore
├── tools/project_transfer/
│   ├── capture_worktree_diff.bat
│   ├── capture_worktree_diff.py
│   ├── package_source_zip.bat
│   ├── package_source_zip.py
│   └── transfer_common.py
├── config/
│   └── qwen4.psd1
├── core/
│   ├── common.ps1
│   └── lifecycle.ps1
├── management/
│   ├── qwen4-menu.ps1
│   ├── server/
│   │   ├── start-qwen4-abliterated.ps1
│   │   ├── stop-qwen4-abliterated.ps1
│   │   ├── status-qwen4-abliterated.ps1
│   │   └── rotate-api-key.ps1
│   └── diagnostics/
│       └── diagnose-qwen4.ps1
├── testing/
│   ├── smoke/
│   │   ├── test-backend.ps1
│   │   └── test-qwen4-api.ps1
│   ├── acceptance/matrix/
│   │   ├── launch-qwen4-matrix.ps1
│   │   ├── run-qwen4-matrix.ps1
│   │   ├── status-qwen4-matrix.ps1
│   │   └── references/
│   ├── harness/
│   │   └── mock_server.py
│   ├── tests/
│   └── run_tests.py
├── optimization/
│   ├── benchmark-qwen4.ps1
│   ├── optimize-qwen4.ps1
│   ├── analyze_matrix.py
│   └── baselines/
├── lab/dev1/
│   ├── lab.py
│   ├── quality_lab.py
│   └── v3_*.py
├── integrations/opencode/
│   ├── opencode_provider.py
│   ├── sync_opencode.py
│   └── verify_opencode.py
└── data/
    ├── state/
    ├── logs/
    ├── benchmarks/
    ├── secrets/
    └── dev1/
```

### Назначение каталогов

| Каталог | Назначение |
|---|---|
| `config/` | Основная конфигурация запуска Qwen4. |
| `core/` | Общие PowerShell-функции, разрешение путей, API, идентификация процессов и lifecycle. |
| `management/` | Главное интерактивное меню, управление сервером и диагностика. |
| `testing/smoke/` | Быстрые проверки backend и HTTP API. |
| `testing/acceptance/matrix/` | Последовательная матрица приёмки 128K и её неизменяемые reference-файлы. |
| `testing/harness/` | Синтетический mock backend для тестирования runner; не является Qwen4 и не измеряет GPU. |
| `testing/tests/` | Автоматические offline/unit/integration tests. |
| `optimization/` | Бенчмаркинг, KV-эксперименты и offline-анализ результатов. |
| `optimization/baselines/` | Зафиксированные performance baselines. |
| `lab/dev1/` | Исходники Dev1 Lab: планировщик, API, host, runner, workloads и отчёты. |
| `integrations/opencode/` | Рабочий Python-коннектор OpenCode `qwen4-abl`. |
| `tools/project_transfer/` | Сбор Git diff и чистого source ZIP для передачи проекта на аудит. |
| `data/` | Runtime-данные: PID, логи, результаты, секреты и состояние Dev1 Lab. Не смешиваются с кодом. |

## Главное меню

Запускайте из корня:

```powershell
.\qwen4-menu.bat
```

Меню умеет:

- находить точки входа и показывать их по функциональным группам;
- принимать номер, ID или часть названия;
- дополнять Tab названия команд, допустимые значения и пути;
- читать верхнеуровневые параметры PowerShell-скриптов и задавать вопросы по их параметрам;
- проверять конкурирующие процессы и блокировать опасный параллельный запуск;
- запускать PowerShell-команды в дочернем процессе, чтобы `exit` в скрипте не закрывал само меню;
- собирать `diff.zip` и timestamped `source_YYYYMMDD-HHMMSS.zip` через отдельную группу `ПЕРЕДАЧА ПРОЕКТА`.

### Подтверждения

Используется стандартная английская нотация:

- `Y/n` — безопасное действие: Enter означает **Yes**;
- `y/N` — изменение состояния, конфигурации, сервера или длительный запуск: Enter означает **No**.

Esc отменяет текущий вопрос. Не заменяйте эти обозначения русскими `Д/Н`: они специально приведены к привычной для CLI-конвенции.

Полезные режимы launcher:

```powershell
.\qwen4-menu.bat -ListOnly
.\qwen4-menu.bat -SelfTest
```

`-SelfTest` разбирает AST параметров всех зарегистрированных PowerShell entry points, проверяет дубли ID и возвращает ненулевой process exit code при ошибке. Это проверка меню и синтаксического разбора, не запуск модели.

## Конфигурация и runtime-пути

Основная конфигурация: `config/qwen4.psd1`.

В ней задаются backend, vendor, GGUF shards, alias, endpoint, context, batch, threads, KV cache, mmap/lazy mode, fit и API-key settings. Относительные пути разрешаются от корня проекта, а не от каталога конкретного скрипта.

Текущий вручную выбранный рабочий профиль после просмотра Final Acceptance:

- `ContextSize = 131072`;
- `BatchSize = 512`, `UBatchSize = 256`, `Threads = 6`;
- `CacheTypeK = q8_0`, `CacheTypeV = q8_0`;
- `FitMode = on`, `LoadMode = mmap`, `LazyMode = on`;
- GPU layer count оставлен автоматическому `--fit`;
- ручной tensor override не задан;
- MTP остаётся выключенным, пока не запрошен явно.

Общие пути runtime:

| Данные | Путь |
|---|---|
| API key | `data/secrets/api-key.txt` |
| Mock-only key | `data/secrets/mock-api-key.txt` |
| Server PID и matrix PID | `data/state/` |
| Указатель на последний log | `data/state/latest-log.txt` |
| Server logs | `data/logs/` |
| Benchmark / matrix runs и их ZIP | `data/benchmarks/` |
| Dev1 host config, планы, runs и corpora | `data/dev1/` |
| Экспорт diff для аудита | `diff.zip` (корень проекта) |
| Полный снимок исходников | `source_YYYYMMDD-HHMMSS.zip` (корень проекта) |

Файлы из `data/` не являются исходниками. Они создаются во время работы и исключены из поставляемого кода, кроме пустых `.gitkeep` для структуры каталогов.

### Перенос существующего API key

Секрет из старой плоской папки `api-key.txt` намеренно не включён в архив. Если требуется сохранить прежний ключ, до запуска сервера скопируйте его в `data/secrets/api-key.txt`. Если старый ключ не нужен, ничего копировать не требуется: сервер создаст новый. После смены ключа синхронизируйте OpenCode через меню.

## Управление сервером

Основные точки входа находятся в `management/server/`:

- `start-qwen4-abliterated.ps1` — проверка файлов, backend preflight, генерация/чтение ключа, безопасный restart и запуск сервера;
- `stop-qwen4-abliterated.ps1` — останавливает только подтверждённый процесс этого пакета;
- `status-qwen4-abliterated.ps1` — health, PID, контекст, RAM/VRAM, pagefile и endpoint;
- `rotate-api-key.ps1` — останавливает управляемый сервер, меняет ключ и очищает пользовательскую переменную окружения.

Общие функции находятся в `core/common.ps1` и `core/lifecycle.ps1`. Все серверные скрипты используют единые пути через `Get-QwenPaths`; не создавайте локальные копии `common.ps1` в функциональных папках.

## Тестирование и приёмка

### Быстрые smoke tests

Через меню доступны:

- backend/GGUF preflight;
- короткий API generation test;
- отдельный tool-call smoke test.

### Фиксированная матрица 128K

Матрица находится в `testing/acceptance/matrix/`. Контекст всех inference-профилей фиксирован на `131072`. Reference-файлы лежат отдельно в `references/`.

Запуск из меню: **Приёмка / Матрица 128K → Запустить матрицу 128K (в фоне)**.

Результаты, telemetry, server logs и ZIP сохраняются в `data/benchmarks/`. Статус можно посмотреть из меню или командой:

```powershell
.\qwen4-menu.bat
```

Выберите `Статус матрицы и текущего случая`.

### Автоматические Python tests

Из корня проекта:

```powershell
py -3 -B testing/run_tests.py
powershell -NoProfile -ExecutionPolicy Bypass -File .\management\qwen4-menu.ps1 -SelfTest
```

Либо запустите обе проверки одной командой: `testgate.bat`. TestGate останавливается на первой ошибке и возвращает ненулевой код.

Тесты используют стандартную библиотеку Python и локальные mock fixtures. Они не требуют загрузки Qwen4 и не запускают реальный GPU inference. В suite входят тесты Dev1 API/core/fixture/runner/report, quality corpus, matrix analysis, OpenCode connector и layout проекта.

## Оптимизация

`optimization/` содержит:

- `benchmark-qwen4.ps1` — захват последней пары timing, текущего сервера или старый режим Matrix;
- `optimize-qwen4.ps1` — контролируемый KV cache эксперимент с baseline, telemetry и rollback;
- `analyze_matrix.py` — offline screening результатов матрицы;
- `baselines/baseline-q8_0-128k.json` — исторический Q8/Q8 U128 reference; не перезаписывать;
- `baselines/working-profile-q8_0-128k-u256.json` — evidence для выбранного оператором рабочего Q8/Q8 U256.

Текущий конфиг установлен на Q8/Q8 U256. Выбор сделан оператором после анализа `final-128k`: кандидат прошёл собственный screening и long-tools case, но автоматический парный gate остался `KEEP_REFERENCE`, поскольку контрольный Q8/U128 не прошёл финальный JSON-only gate. Это ручное решение о рабочем профиле, а не утверждение, что automated gate или production approval прошли. Исторический reference U128 сохранён отдельно.

Результаты новых запусков пишутся в `data/benchmarks/` и `data/dev1/`. Экспорты для передачи проекта (`diff.zip`, `source_YYYYMMDD-HHMMSS.zip`) создаются в корне проекта и исключены из Git через `.gitignore`.

## Dev1 Lab

`lab/dev1/` содержит отдельный экспериментальный harness:

- offline import/screening/planning;
- probe, pilot, validation и отдельный MTP plan;
- host/backend provenance и integrity checks;
- строго последовательный runner, telemetry, resume и report.

Команды запускаются через пункт Dev1 Lab в меню. Live inference требует отдельного подтверждения `--execute` и дополнительного ввода `EXECUTE`. По умолчанию `run` — DRY RUN. Dev1 Lab проверяет PID матрицы в `data/state/matrix-runner.pid` и не должен конкурировать с v2 сервером/матрицей.

`testing/harness/mock_server.py` — только синтетический тестовый сервер для проверки протокола и runner. Его результаты не являются измерениями Qwen4.

## Финальная приёмка 128K после завершённой v2

В меню **DEV1 LAB → final-run** укажите ZIP или каталог завершённой матрицы v2. Существующий архив данных не включён в исходники. Сначала остановите production/v2 llama-server (18082) и исходный сервер (18081), не запускайте OpenCode-запросы параллельно. По умолчанию host берётся из фактической папки проекта и известных путей LM Studio; при отличиях используйте `make-host` и отредактируйте `data/dev1/host.json`.

Контекст всех профилей 131072, backend commit 59b7165, batch 512, threads 6, fit 1024, mmap/lazy, Flash Attention ON. Проверяются Q8/Q8 U128 (новый контроль на новой нагрузке), Q8/Q8 U256, Q4/Q4 U256, Q4/Q8 U256, Q4/Q4 U256 MTP1 или явно выбранный MTP3. Старые 109421-токенные performance запросы не повторяются. Q8/U256 необходим, чтобы отделить эффект ubatch от квантования KV.

Первый этап: короткий полный sandboxed tool/coding roundtrip на каждом профиле, затем один калиброванный корпус 123000 ±128 входных токенов; четыре точных ответа retrieval/reasoning, измерение переиспользования кеша, отдельная 1536-токенная генерация в тёплом контексте. Время и качество считаются отдельно. Второй этап запускается автоматически только для прошедшего кандидата: Q8 контроль и выбранный профиль получают одинаковый независимый 110000-токенный coding/tool corpus (оставляется запас под результаты инструментов). При отсутствии допустимого кандидата второй этап пропускается. Техническая ошибка останавливает прогон с сохранением доказательств, успешные случаи при `--resume` не повторяются.

Команды из корня (PowerShell; `--execute` явно разрешает инференс):

```powershell
python -B lab/dev1/lab.py final-run "C:\path\to\completed-v2.zip"
python -B lab/dev1/lab.py final-run "C:\path\to\completed-v2.zip" --mtp-depth 3 --execute
python -B lab/dev1/lab.py final-status
```

Для завершённых старых запусков используйте read-only аудит (выходной JSON вне каталога запуска):

```powershell
python -B lab/dev1/lab.py final-audit "data/dev1/runs/final-128k" --historical "C:\path\to\completed-v2.zip" --out "data/dev1/final-128k-audit.json"
```

Он проверяет сохранённые артефакты, воспроизводит SSE, счётчики и verdict без запуска GPU. Старый `KEEP_REFERENCE` сохраняется; `REFERENCE_CONTROL_FAILED` означает несостоявшееся парное сравнение, не отклонение кандидата. Markdown-ограждения диагностируются отдельно, но не проходят строгий JSON-gate. Импорт v2 сверяет финал, checkpoint и сырые данные и фиксирует content SHA-256. После обновления кода старые live-run нельзя продолжать с `--resume`: provenance изменилось. Сохраняйте старый архив и используйте новый run-name для нового эксперимента.

Первая команда только печатает план. Вторая использует экспериментальный MTP3 на подтверждённом историческом backend; без `--mtp-depth 3` используется MTP1. Сохраните тот же путь, MTP depth и `--run-name` при resume. `--resume --retry-failed` разрешено только после разбора FAILED. В меню live-run запускается отдельным процессом; статус — `final-status`, а stdout/stderr в `data/dev1/launch-logs/`.

Отчёт `data/dev1/runs/final-128k/final-report.json` и `.md`, итоговый архив `data/dev1/exports/final-128k.zip`. Отдельные сырые артефакты, SHA-256, frozen corpora и телеметрия сохраняются в run-каталоге. Для этого запуска автоматический результат остался `KEEP_REFERENCE`: контроль Q8/U128 провалил финальный JSON-only gate, хотя кандидат Q8/U256 прошёл собственный screening и независимый long-tools case. Поэтому автоматическое парное сравнение не считается пройденным. После просмотра результатов оператор отдельно выбрал Q8/Q8 U256 как рабочий профиль и изменил `config/qwen4.psd1`; доказательства и ограничение решения сохранены в `optimization/baselines/working-profile-q8_0-128k-u256.json`. Фактический OpenCode CLI verify/chat, длительная реальная нагрузка и проверка рестарта остаются отдельными проверками.

## Передача проекта на аудит

В меню есть два read-only экспорта (группа `ПЕРЕДАЧА ПРОЕКТА`):

- `capture-diff` создаёт `diff.zip` в корне проекта. В него входят изменения tracked-файлов относительно `HEAD` (staged + unstaged), новые неигнорируемые файлы, binary patch, Git status/stat, диагностика whitespace и path-only дерево рабочего дерева. В отличие от обычного `git diff`, untracked-файлы добавляются явно.
- `package-source` создаёт уникальный `source_YYYYMMDD-HHMMSS.zip` в корне проекта: полный чистый снимок исходников, `SOURCE_TREE_INDEX.txt` и `SOURCE_MANIFEST.json` с SHA256 каждого включённого файла.

CLI-обёртки находятся в `tools/project_transfer/`. `capture_worktree_diff.bat` требует Git for Windows; `package_source_zip.bat` работает без Git. Оба используют `py -3 -B`.

Оба экспортёра исключают `.git`, секреты, `data/state/latest-log.txt`, PID, локальные логи, `data/state`, `data/logs`, `data/benchmarks`, `data/dev1` runtime payloads, кэши и веса модели. В tree index показываются имена runtime-каталогов, но не их содержимое. Diff ZIP может содержать реальные изменения кода/конфигурации: перед отправкой просмотрите `diff.patch` и `WORKTREE_TREE.md`. Source ZIP предназначен для воспроизводимого обзора исходников; локальные host.json, планы, run evidence и секреты в него не входят.

Оба архива — `diff.zip` и `source_YYYYMMDD-HHMMSS.zip` — создаются в корне проекта и явно добавлены в `.gitignore` (`/diff.zip`, `/source_*.zip`). Повторная упаковка не захватывает предыдущие ZIP и не создаёт рекурсивный рост.

`data/state/latest-log.txt` явно добавлен в `.gitignore`. Если он уже был ранее добавлен в Git index, правило ignore само по себе не прекращает отслеживание. Проверьте `git ls-files --error-unmatch data/state/latest-log.txt`; если команда находит файл, один раз выполните `git rm --cached -- data/state/latest-log.txt` (локальный файл останется на диске).

## OpenCode: рабочий коннектор qwen4-abl

Используется Python-коннектор из `integrations/opencode/`:

- `opencode_provider.py` — общий код probe, построения provider block, безопасного JSONC parsing/writing и verify;
- `sync_opencode.py` — идемпотентная регистрация актуального model ID и context window из живого сервера;
- `verify_opencode.py` — сверка конфигурации OpenCode с работающим сервером; `--chat` добавляет короткий inference smoke.

В меню доступны:

- `sync` — записать/обновить provider block с backup;
- `check` — только проверить расхождения, без записи;
- `verify` — сверить model ID и context;
- `verify-chat` — то же плюс короткий chat-запрос.

Коннектор принимает только явные HTTP loopback endpoints (`127.0.0.1`/`localhost` с портом, путь `/v1`); не следует редиректам и не использует системный HTTP proxy. `verify-chat` проверяет idle slot, ожидаемый model ID, точный `OK` и `stop`, но это прямой API smoke, а не запуск OpenCode CLI.

Коннектор использует provider ID `qwen4-abl` и общий ключ `data/secrets/api-key.txt`. При наличии JSONC-комментариев коннектор отказывается переписывать файл, если явно не разрешена потеря комментариев. Существующая конфигурация OpenCode не заменяется целиком: обновляется только принадлежащий коннектору provider block.

Старая альтернативная реализация `qwen4-direct` (`setup-opencode.ps1`) удалена из проекта, чтобы не было двух конкурирующих способов подключения. Актуальная интеграция — только Python-коннектор `qwen4-abl`.

## Что намеренно не включено в архив

- API keys и любые секреты;
- `server.pid`, `matrix-runner.pid`, `data/state/latest-log.txt`;
- ранее созданные `diff.zip` и `source_*.zip` в корне проекта;
- накопленные логи и результаты benchmark/matrix;
- `__pycache__`, `.pyc`, временные файлы;
- старая нерабочая интеграция OpenCode `qwen4-direct`.

Это не потеря исходников: runtime-состояние будет создано заново при первом запуске, а исходные baseline/reference JSON сохранены в `optimization/baselines/` и `testing/acceptance/matrix/references/`.
