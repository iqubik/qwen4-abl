# Qwen4 Local Lab

Локальная лаборатория для запуска Qwen4-35B-A3B Abliterated через `llama-server`, управления сервером, измерения производительности на фиксированном контексте 128K, проверки качества, оптимизации параметров и работы с coding-agent клиентами.

Главная точка входа — `qwen4-menu.bat` в корне проекта. Меню запускает пользовательские инструменты, а runtime-данные, логи, планы, результаты и секреты хранятся отдельно в `data/`.

## 1. Внешнее программное обеспечение

Проект рассчитан на Windows 10/11 x64.

| Приложение | Роль в рабочем окружении | Официальный сайт |
|---|---|---|
| **LM Studio** | Менеджер локальных моделей и сохранённый альтернативный llama.cpp CUDA backend. Текущий сервер использует выбранный upstream backend проекта. | [lmstudio.ai/download](https://lmstudio.ai/download) |
| **LM Studio Bionic** | Отдельное agent-приложение LM Studio для работы с локальными моделями, документами и кодом. Это самостоятельное приложение, не замена установленному LM Studio runtime. | [Bionic — официальный сайт](https://lmstudio.ai/) · [документация Bionic](https://lmstudio.ai/docs/bionic) |
| **OpenCode** | Coding-agent клиент. В проекте есть собственный provider `qwen4-abl`, синхронизация конфигурации и verify/chat. | [opencode.ai](https://opencode.ai/) |

Bionic и OpenCode — клиентские приложения. Upstream backend и его CUDA runtime устанавливаются в проект; LM Studio runtime нужен только при переключении на сохранённую альтернативу. Сам `llama-server` может работать независимо от клиентских приложений.

Дополнительно:

- Embedded CPython 3.13.3 в `core/python313/`. Системный Python, если он установлен у пользователя, проектом не обнаруживается и не используется;
- NVIDIA GPU, совместимый драйвер CUDA и `nvidia-smi`;
- выбранный upstream llama.cpp backend с поддержкой Qwen4 и требуемых CLI-параметров; LM Studio backend остаётся альтернативой.

## 2. Установка и первый запуск

1. При необходимости переключения на альтернативный backend установите LM Studio и подходящий llama.cpp CUDA backend. Текущий upstream backend можно установить и проверить через меню проекта.
2. Установите Bionic и/или OpenCode, если планируете использовать эти интерфейсы.
3. Распакуйте проект в `%USERPROFILE%\.lmstudio\qwen4-abl` либо в другой рабочий каталог.
4. Проверьте `config/qwen4.psd1`: backend directory, CUDA vendor directory, `ModelDirectory`, имена двух GGUF shard, порт и параметры.
5. Если модель ещё не установлена, используйте меню **МОДЕЛИ / HUGGING FACE** — описание ниже.
6. Запустите `qwen4-menu.bat`.
7. Выполните **Проверка backend / GGUF**, затем **Статус сервера** и API smoke test.
8. Для OpenCode откройте **ИНТЕГРАЦИИ / OPENCODE → sync**, затем `check` и `verify`.

При первом запуске сервер создаёт API-ключ в `data/secrets/api-key.txt`, если `UseApiKey = $true`. Секреты не хранятся в исходниках и не должны попадать в архивы или отчёты.

## 3. Hugging Face: проверка, установка и загрузка моделей

Откройте главное меню → **МОДЕЛИ / HUGGING FACE**. Это менеджер, а не только команда скачивания: он показывает, что уже установлено, где именно находится HF CLI и в каком состоянии файлы модели.

### Что проверяется при входе в меню

Менеджер проверяет три независимых состояния:

1. **Embedded Python** — целостность `core/python313` и запуск именно проектного CPython 3.13.3.
2. **Project HF venv** — изолированное окружение `.venv/hf`. В нём находятся `huggingface_hub`, `hf_xet` и их зависимости. Оно создаётся на основе embedded runtime.
3. **Файлы модели** — оба GGUF shard из `config/qwen4.psd1`. Для шардов проверяется размер. Для включённого проектора и адаптера дополнительно проверяется SHA-256.

Системный Python, `py.exe`, системный HF CLI, pipx и Conda не опрашиваются, не используются и не изменяются. Наличие или отсутствие этих установок на компьютере пользователя не влияет на проект.

### Действия в меню

| Пункт | Что делает | Что не затрагивает |
|---|---|---|
| **Status** | Проверяет embedded runtime, `.venv/hf`, версию `huggingface_hub` и все включённые компоненты GGUF. | Ничего не устанавливает и не скачивает. |
| **Install / Update** | Создаёт `.venv/hf` на основе embedded Python либо обновляет `huggingface_hub` и `hf_xet` внутри него. При первой установке получает официальный bootstrap pip. | Системный Python, другие окружения, HF cache и файлы моделей. |
| **Reinstall** | Временно переименовывает `.venv/hf` в backup, создаёт его заново; при ошибке восстанавливает старое окружение. | Embedded runtime, системный Python, HF cache и файлы моделей. |
| **Uninstall** | Удаляет только распознанный `.venv/hf`. Перед удалением требуется ввести `REMOVE HF VENV`. | Embedded runtime, системный Python, другие окружения, HF cache и скачанные модели. |
| **Download current Qwen4** | Загружает недостающие файлы комплекта в `ModelDirectory`. | Другие модели и существующие shard без отдельного подтверждения замены. |
| **Download custom** | Загружает выбранные файлы другого `owner/repository` в указанный каталог LM Studio. | Другие репозитории и файлы вне указанного каталога. |

**Важно про удаление.** Пункт **Uninstall** удаляет только `.venv/hf` внутри репозитория. Embedded runtime `core/python313`, системные установки Python, другие venv, HF cache и скачанные модели остаются нетронутыми. Если на компьютере уже установлен системный HF CLI, проект его намеренно игнорирует.

### Как проверить загрузчик, не скачивая 32 ГБ

1. Запустите `qwen4-menu.bat`.
2. Откройте **МОДЕЛИ / HUGGING FACE**. На первом экране увидите состояние embedded runtime, `.venv/hf` и модели.
3. Если `Project HF venv: ready`, CLI готов. Если окружение отсутствует или неполное, выберите **Install / Update**. Если оно повреждено, используйте **Reinstall**. Системные Python и HF CLI не участвуют.
4. Выберите **Download current Qwen4**. Сначала выполняется `hf download --dry-run`: проверяется доступность файлов в репозитории и параметры запроса, но сами GGUF не скачиваются.
5. Если dry-run успешен, появится отдельное подтверждение. Только ввод `DOWNLOAD` запускает реальную загрузку.
6. После завершения снова откройте Status: все включённые файлы должны иметь состояние `PASS`, а модель — `installed`.

Текущий репозиторий: [SC117/Qwen4-35B-A3B-abliterated-UD-GGUF](https://huggingface.co/SC117/Qwen4-35B-A3B-abliterated-UD-GGUF). Два шарда из `UD-IQ4_XS/` занимают около 29,8 GiB. Вместе с проектором и LoRA полный комплект занимает около 30,7 GiB. После проверки файлы размещаются непосредственно в `ModelDirectory`.

Если загрузка прервётся, повторите то же действие: Hugging Face Hub поддерживает resume в staging-каталоге `.hf-qwen4-download`. Исправные файлы сохраняются при докачке. Замена повреждённых файлов или повторная загрузка всего исправного комплекта требует явного согласия.

### Дополнительный CLI

Для диагностики без меню доступны команды из корня проекта:

```powershell
# Состояние embedded runtime, HF venv и GGUF shard
.\core\python313\python.exe -B .\tools\model_download\hf_model.py status

# Установка/обновление только в .venv/hf
.\core\python313\python.exe -B .\tools\model_download\hf_model.py install

# Переустановка только project venv (требует явного --yes)
.\core\python313\python.exe -B .\tools\model_download\hf_model.py reinstall --yes

# Удаление только project venv (требует явного --yes)
.\core\python313\python.exe -B .\tools\model_download\hf_model.py uninstall --yes
```

Для скачивания CLI предлагает сначала `--dry-run`, затем `--execute`. Предпочтительный пользовательский путь — меню: оно показывает состояние embedded runtime и проектного HF venv и объясняет последствия каждого действия. Все команды Python запускаются с `-B`.

## 4. Рабочая модель и конфигурация

Текущая модель:

`SC117/Qwen4-35B-A3B-abliterated-UD-GGUF` → `UD-IQ4_XS` → два GGUF shard. Из корня того же репозитория загружается настроенный проектор `mmproj-BF16.gguf`. При выбранном Upstream с включённым адаптером также нужен `qwen4-35b-a3b-multilingual-fix.gguf` из `LPFchan/Qwen4-35B-A3B-Multilingual-Fix-LoRA`. Автоматическая установка поддерживает эти имена в `ModelDirectory`. Пустые пути отключают соответствующие компоненты.

Сейчас выбран **Upstream llama.cpp b13145**; установленный LM Studio 2.86.1 сохранён как альтернативный backend. В конфигурации закреплены alias `qwen4-abliterated-ud-iq4-xs`, loopback endpoint и отдельный порт проекта.

### Текущий рабочий профиль

Это выбранный оператором профиль личной пробной эксплуатации на момент обновления README, а не утверждение о найденном глобальном оптимуме:

| Параметр | Значение |
|---|---:|
| Backend | Upstream llama.cpp b13145; LM Studio 2.86.1 оставлен альтернативой |
| Context | `131072` |
| Batch | `1024` |
| UBatch | `512` |
| Threads | `6` |
| K cache | `q8_0` |
| V cache | `q8_0` |
| MTP | Включается только отдельным параметром запуска; не является постоянным состоянием профиля |
| Flash Attention | ON |
| Fit | ON, автоматический |
| Load / Lazy | mmap / on |
| Vision projector | `mmproj-BF16.gguf`, загружается на CPU через `--no-mmproj-offload` |

Конфигурация: `config/qwen4.psd1`. Исторический V4 reference Q8/Q8 B512/U256 сохранён в `optimization/baselines/working-profile-q8_0-128k-u256.json`; это запись прежнего исследования, а не текущий профиль. Исторический baseline Q8/Q8 U128 не переписывается.

Эксперименты не должны автоматически менять постоянную конфигурацию. Переключение профиля — отдельное операторское решение с backup и diff.

## 5. Главное меню

Запуск:

```powershell
.\qwen4-menu.bat
```

Меню поддерживает номер, ID или часть названия, Tab autocomplete и безопасные подтверждения:

- `Y/n` — безопасное действие, Enter означает Yes;
- `y/N` — изменение состояния, конфигурации, серверный или длительный запуск, Enter означает No;
- Esc отменяет вопрос.

Основные группы и инструменты:

| Группа | Инструмент | Для чего нужен |
|---|---|---|
| Управление сервером | Start / Stop / Status / Rotate API key | Управление только принадлежащим проекту `llama-server`, проверка состояния и ключа. |
| Диагностика | Backend / GGUF preflight | Проверка путей, backend, CUDA vendor и файлов модели. |
| Тестирование | API smoke / tool smoke | Короткая проверка генерации и tool-call на живом сервере. |
| Тестирование | **TestGate** | Запускает `core/python313/python.exe -B testing/testgate.py`; тот сохраняет логи, запускает Python suite и затем PowerShell Menu SelfTest. Не запускает модель. |
| Приёмка / Матрица 128K | Legacy matrix / status | Старая фиксированная матрица и просмотр её статуса; исторические результаты сохраняются. |
| Dev1 Lab | Import v2, screening, validation, final-run, audit, report, bundle | Импорт доказательств, построение планов, последовательные прогоны, проверка и упаковка результатов. |
| Dev1 Lab / V4 | Guided wizard, capability probe, adaptive plan, run, report, refinement | Пошаговая подготовка и запуск адаптивной оптимизации Q8/Q8 U256. |
| Quality Lab | Generate / score | Создание воспроизводимого корпуса и строгая проверка ответов модели. |
| Optimization | Analyze matrix / benchmark | Анализ уже сохранённых измерений и отдельные legacy эксперименты. |
| Интеграции / OpenCode | Sync / Check / Verify / Verify-chat | Обновление provider `qwen4-abl`, сверка модели и живого API. |
| Модели / Hugging Face | Status / Install / Reinstall / Uninstall / Download | Управление HF CLI только в `.venv/hf` на основе embedded Python; загрузка моделей в LM Studio. |
| Тестирование | Mock backend | Синтетический HTTP/SSE backend для тестирования runner; не является Qwen4 и не измеряет GPU. |

### TestGate

В корне находится `testgate.bat`. Его можно запустить напрямую или через пункт **ТЕСТИРОВАНИЕ → TestGate**.

```powershell
.\testgate.bat
```

`testgate.bat` запускает `testing/testgate.py`, который последовательно выполняет Python suite и PowerShell Menu SelfTest. Вывод обоих этапов показывается в консоли и сохраняется в отдельной папке каждого прогона:

```text
 tmp/testgate/YYYYMMDD-HHMMSS-PID/
 ├── testgate.log
 ├── python-tests.log
 ├── python-test-timings.json
 ├── powershell-selftest.log
 └── temp/                 # временные файлы текущего прогона
```

В Python suite перед запуском каждого теста выводится `[TEST START]` с его полным именем. После завершения выводится `[TEST DONE]` с результатом и временем. Долгие integration/entrypoint тесты через 5 секунд, а затем раз в 10 секунд показывают `[HEARTBEAT]` с именем выполняемого теста и прошедшим временем. Это позволяет отличить медленный тест от зависшего процесса.

В конце Python suite печатается сумма времени отдельно для `unit`, `integration` и `entrypoint`, а также `TOP 10 SLOWEST TESTS`. Машиночитаемые измерения сохраняются в `python-test-timings.json`: там есть длительность каждого теста, статус, категория, итоги категорий и TOP-10. Категории назначаются явно по тестовым модулям; новый модуль без категории блокирует запуск до явного назначения.

Границы категорий: `unit` — изолированная логика и проверки данных; `integration` — взаимодействие модулей, файловой системы, Git, локального HTTP/SSE и дочерних процессов; `entrypoint` — запуск реальных пользовательских CLI-команд и проверка их выходных артефактов.

В конце TestGate цветом выводит абсолютные пути к `testgate.log`, каталогу прогона и `python-test-timings.json`. Для передачи аудита достаточно `testgate.log`; JSON нужен для отдельного анализа длительности.

Все временные файлы наших тестов и runtime-компонентов направляются в `tmp/` внутри репозитория через `QWEN_PROJECT_TEMP`, `TEMP`, `TMP` и `TMPDIR`. `testing/run_tests.py` отказывается работать, если `QWEN_PROJECT_TEMP` указывает за пределы `tmp/`. Системный `%TEMP%` не используется. `tmp/AGENTS.md` сохраняется как документация; сгенерированные файлы и логи из `tmp/` исключены из Git, Source ZIP и Diff ZIP.

Python suite не ограничивается проверкой функций по отдельности:

- запускает `--help` у каждого зарегистрированного в меню Python entrypoint под тем же `sys.executable`, которым запущен TestGate; это ловит ошибки импорта и запуска;
- выполняет CLI smoke для `make-host`, Source Maker и Diff Maker, включая создание и проверку ZIP;
- выполняет Dev1 runner process integration через синтетический HTTP/SSE mock backend на Windows и POSIX: запуск/остановка дочернего процесса, ownership, resume, telemetry gates и MTP evidence; реальные веса, llama-server и GPU для этого не используются;
- тест загрузчика использует маленькие фиктивные shard-файлы и аварийно откажется создавать тестовый файл больше 1 MiB.

Эти проверки не скачивают модели и не заменяют реальный inference acceptance. Menu SelfTest проверяет PowerShell AST зарегистрированных entry points, дубли ID и корректное завершение процесса.

### Dev1 GPU telemetry и защитная остановка

Постоянные GPU telemetry и watchdog находятся в `lab/dev1/v3_host.py` внутри существующих `Telemetry` и `OwnedServer`; отдельный временный watchdog для запуска Dev1 не нужен. Runner получает валидный GPU sample до запуска backend, затем единственный фоновый sampler опрашивает выбранную карту каждые 5 секунд. Каждый вызов `nvidia-smi` ограничен 5 секундами; по таймауту завершившийся дочерний процесс не накапливается.

Пороговая политика памяти хранится в локальном `data/dev1/host.json` и попадает в provenance и `run.json`: `min_free_vram_mib=28`, `min_free_ram_mib=512`, `memory_critical_samples=2`. Изменить пороги можно в host JSON без редактирования Python. `Fit Target` — отдельный параметр инференса, memory guard его не меняет.

Телеметрия различает `NORMAL`, `PRESSURE` и `CRITICAL`. Значения ниже 192 MiB dedicated VRAM, 3072 MiB доступной RAM или 2048 MiB остатка system commit журналируются как `PRESSURE` и сами по себе не останавливают запрос. `CRITICAL` наступает после двух последовательных валидных замеров ниже настроенных порогов RAM/VRAM либо двух замеров с исчерпанным system commit. Срабатывание немедленно завершает только принадлежащий лаборатории backend и фиксирует подтверждение остановки. Одиночный низкий замер не создаёт итоговый `FAILED`.

Сохраняются доступная и общая физическая RAM, system commit charge/limit/available, dedicated GPU memory, working set/private bytes backend и memory pressure. На этом стенде `nvidia-smi` не предоставляет используемую лабораторией телеметрию shared GPU memory; прямое потребление pagefile также не измеряется. `commit_available_gib` — остаток системного commit, а не свободное место pagefile на диске. Эти ограничения не трактуются как доступная CUDA-память.

- До 85 °C действует обычный режим; 86–87 °C записываются как повышенное внимание; 88–89 °C отмечаются предупреждением.
- Один валидный sample 90 °C допускает продолжение наблюдения; два последовательных валидных sample 90 °C останавливают принадлежащий лаборатории backend. Валидный sample от 91 °C останавливает его сразу.
- Ошибка или timeout опроса временно переводят телеметрию в `DEGRADED`; недавняя температура сохраняется, а свежий sample восстанавливает состояние. Максимальный возраст данных — 30 секунд при температуре ниже 88 °C, 10 секунд при 88–89 °C. После sample 90 °C следующий неудачный опрос останавливает запуск. Без первого валидного sample GPU-нагрузка не начинается.
- Терминальная причина сохраняется в `result.json` как `reason_code`: `THERMAL_LIMIT`, `TELEMETRY_LOST`, `WATCHDOG_FAILURE`, `MEMORY_GUARD`, `RUNNER_FAILURE`, `MANUAL_STOP` или `NORMAL_COMPLETION`. Перегрев и потеря телеметрии до запуска завершают прогон с FAILED. Подтверждённая нехватка памяти до запуска допускает пропуск случая.

Остановка посылает `CTRL_BREAK_EVENT`, ждёт до 3 секунд, затем завершает только собственный процесс backend через сохранённый process handle; Windows Job Object с kill-on-close очищает принадлежащие runner дочерние процессы. Чужие процессы не ищутся для завершения и не затрагиваются. Не изменяйте температурные/питательные лимиты карты для обхода защиты.

Для ручной остановки нажмите `Ctrl+C` в той же консоли, где запущен Dev1 `run`; отдельной команды stop для этого runner нет. Причина сохранится как `MANUAL_STOP`, после чего runner закроет свой backend через описанный handle/Job механизм. Не завершайте процессы по общему имени и не используйте PID из старого лога.

`testing/tests/test_v3_telemetry.py` проверяет NORMAL/PRESSURE/CRITICAL, восстановление после единичного всплеска, подтверждение двумя замерами, OOM, telemetry timeout и реальное завершение тестового процесса. `test_v3_runner.py` проверяет, что Pilot-подобный запрос проходит при 3.43 GiB RAM и 156 MiB VRAM. Тесты и полный TestGate не запускают модель и не создают GPU-нагрузку: реальную температурную и функциональную приёмку выполняет отдельный Pilot A.

Исторический Pilot A использовал отдельный временный watchdog; его логи и provenance остаются первичными артефактами того запуска. После изменений исходников новые прогоны получают новый provenance fingerprint, а старые результаты не переписываются.

## 6. Adaptive Optimization Matrix v4

Исторический V4 screening использовал reference **Q8/Q8, Batch 512, UBatch 256, Threads 6, MTP OFF**. Он остаётся сравнительной базой тех измерений и не описывает текущие эксплуатационные настройки. Это не заявление о найденном глобальном оптимуме; reference измерялся заново в каждой серии с кандидатами.

Для обычного использования не нужно вручную вызывать `make-host`, `v4-probe` и `v4-plan` по отдельности. Откройте **Dev1 Lab → V4: пошаговая подготовка и запуск screening**. Мастер последовательно проведёт все подготовительные этапы и объяснит, что делает каждый из них.

### Что делает мастер

**Шаг 1 — host.json.** Это локальная карта путей: `llama-server.exe`, два GGUF shard, CUDA vendor directory, корень проекта, отдельный порт лаборатории `18083`, защищённый рабочий порт `18082` и индекс GPU. Секретов в файле нет.

- Если `data/dev1/host.json` отсутствует, мастер создаст его из актуального `config/qwen4.psd1`.
- Если файл уже существует, мастер покажет пути и спросит, использовать ли его. Ответ `N` сохраняет старый файл в backup и создаёт новый.
- Затем проверяется наличие backend, обоих shard, vendor directory и корня проекта. Если путь не найден, мастер останавливается до probe.

**Шаг 2 — capability probe.** Запускаются только `llama-server.exe --version` и `llama-server.exe --help`. Модельные веса не загружаются, инференс не выполняется. Проверяются закреплённый commit `59b7165`, обязательные CLI-флаги, поддержка MTP и MoE Expert Cache. Результат сохраняется в уникальный файл под `data/dev1/capabilities/`. Если backend обновлён или его возможности отличаются, план строится по новому probe.

**Шаг 3 — v4-plan.** Это офлайн-построение плана: GPU и сервер не запускаются, `config/qwen4.psd1` не изменяется. Мастер спрашивает число случаев, включая контрольный профиль: 8, 12, 18 или полный доступный набор (до 23). Полный набор зависит от возможностей backend: неподдерживаемые MTP/MoE варианты исключаются автоматически.

Перед сохранением мастер показывает все профили и грубую оценку времени. Полная серия — ориентировочно 5–6,5 часов по длительности предыдущего cold-прогона Q8 U256; фактическое время зависит от запуска backend и каждого профиля. Все случаи выполняются последовательно.

### Что входит в screening

Каждый случай сохраняет контекст 131072 и использует один холодный запрос примерно на 109421 входной токен и 192 выходных токена. Проверяются:

| Направление | Значения |
|---|---|
| Batch / UBatch | 512/384, 512/512, 1024/256, 1024/512, 1024/768, 1024/1024, 2048/512, 2048/1024 |
| MTP | Depth 1 и 3, если разрешены capability probe и backend gate |
| MoE Expert Cache | 256, 512, 1024 MiB, если backend распознаёт параметр |
| Fit target | 768, 1280, 1536, 2048 MiB |
| CPU threads | 4, 8, 12 |
| Batch threads | 6, 12 |

UBatch 768/1024 и Expert Cache могут упереться в доступную память; runner обязан остановить небезопасный случай через существующий memory guard. Не обходите этот guard.

### Запуск реальной матрицы

После построения плана мастер отдельно спрашивает, запускать ли screening сейчас. Если ответить `N`, план останется сохранённым в `data/dev1/plans/`; позже его можно выбрать через **Dev1 Lab → run**. Никакого инференса в этом случае не происходит.

Если ответить `Y`, мастер:

1. Проверит, что процессный scan доступен и нет работающих серверов, legacy matrix или конкурирующих inference/optimizer процессов.
2. Спросит имя запуска и таймаут одного запроса (3600, 5400 или 7200 секунд).
3. Покажет итоговую команду и потребует вручную ввести `EXECUTE`.
4. Запустит случаи последовательно. Каждый случай использует принадлежащий лаборатории backend на порту 18083; перед запуском проверяются protected ports, backend/model/code provenance, RAM/VRAM и telemetry.
5. Сохранит checkpoint и evidence под `data/dev1/runs/<имя-запуска>`.

При технической ошибке runner останавливается, сохраняет состояние и не маскирует ошибку как PASS. После разбора причины тот же план можно возобновить через **Dev1 Lab → run** с параметром resume. По завершении мастер может сформировать JSON/Markdown report.

**Границы результата:** screening — это ранжирование, а не production acceptance. Каждый профиль получает один cold performance run; warm workload, точное качество и реальная OpenCode-сессия здесь не проверяются. Оценка mixed time экстраполирует короткий decode до 4096 токенов и является эвристикой, а не измеренным временем агентской работы. MTP-кандидаты проходят полноценную проверку только на следующем этапе.

### Этап 3. Adaptive refinement / ABBA validation

После one-factor screen `v4-combine-plan` использует измеренные результаты, выбирает лучший прошедший профиль в каждом доступном измерении и строит ограниченный набор парных комбинаций. При малом бюджете первый этап равномерно распределяет случаи по Batch/UBatch, MTP, MoE Cache, Fit Target и потокам.

Запустите комбинационный план через обычный `run` с явным `--execute`, затем создайте `v4-report`. Только после завершённого combination-screen `v4-refine-plan` выбирает одного из трёх лучших измеренных кандидатов и создаёт 12 парных случаев:

- рабочий reference Q8/Q8 U256 и кандидат;
- последовательность ABBA на двух seed (281 и holdout 593);
- три workload: warm multi-turn, near-capacity exact quality и sandboxed code repair/tool workflow.

План можно создать отдельно для кандидата №1, №2 или №3. Затем `show-plan`, DRY RUN, явное `EXECUTE`, `status` и `report`.

Даже положительный результат не меняет `config/qwen4.psd1` автоматически. Две парные серии — ограниченное свидетельство, не статистическая эквивалентность. Перед сменой рабочего профиля остаются реальный OpenCode CLI verify/chat, длительная нагрузка, restart/recovery и ручная проверка provenance.

## 7. Dev1 Lab: основные команды

Все команды доступны из меню **DEV1 LAB**. Для нового цикла v4 используйте пункт **V4: пошаговая подготовка и запуск screening**; он сам создаст или проверит `host.json`, выполнит capability probe и построит план. Отдельные команды оставлены для диагностики и ручного управления.

- `make-host` — создать локальный `host.json` из актуального `config/qwen4.psd1`; файл содержит пути backend/model/vendor и параметры лаборатории, но не секреты. Существующий файл не перезаписывается автоматически.
- `import-v2` — импортировать завершённую историческую матрицу; проверяет целостность и пригодность доказательств.
- `plan-screen` / `plan-validate` / `plan-mtp` — legacy планы v3.
- `v4-probe` / `v4-plan` / `v4-combine-plan` / `v4-refine-plan` — capability probe, one-factor screen, построение комбинаций из результатов и ABBA validation.
- `run` — dry-run по умолчанию; live требует `--execute` и подтверждения через меню.
- `status` — состояние runner и checkpoint.
- `report` / `v4-report` — offline анализ завершённых результатов.
- `final-audit` — независимое воспроизведение доказательств без GPU.
- `bundle` / `final-bundle` — упаковка завершённых результатов.

Результаты, планы, host configuration, corpora и логи Dev1 хранятся в `data/dev1/`. Не помещайте их в публичные исходники.

## 8. OpenCode integration

В `integrations/opencode/` находятся:

- `opencode_provider.py` — provider `qwen4-abl`;
- `sync_opencode.py` — `sync` и `check` конфигурации;
- `verify_opencode.py` — сверка с живым сервером и короткий chat verify.

Синхронизация обновляет model ID и context window по данным сервера и создаёт backup конфигурации. `verify-chat` выполняет реальный inference-запрос и поэтому не должен запускаться параллельно с матрицей или другим inference.

`UpstreamLora` в `config/qwen4.psd1` включает языковой адаптер на Upstream с силой 1.0. Пустое или отсутствующее значение отключает адаптер. При активном адаптере сервер использует thinking-пресет из `config/lora-sampling.json` для запросов без явных параметров генерации, даже если в шаблоне запроса отключён thinking. После штатного `sync` OpenCode отправляет параметры явно: HIGH использует thinking, FAST — non-thinking.

## 9. llama.cpp backends

LM Studio 2.86.1 and the official upstream llama.cpp Windows CUDA 12 build are available for the same model and inference profile. Select between them with **Переключить backend** in the main menu; if the server is running, the menu warns that its KV cache will be cleared. A failed start restores the previous backend and server. **Статус сервера и памяти** reports the selected and actual running backend.

LM Studio files remain in `%USERPROFILE%\.lmstudio\extensions\backends`. The independently installed upstream release is under `backends/upstream/<build>-<commit>/`; runtime binaries are ignored by Git. Choose **Скачать / проверить upstream llama.cpp** in the server menu and confirm to install the pinned official b13145 Windows x64 CUDA 12.4 release. The installer checks the existing files and `llama-server --version/--help` first, so a valid installation is left untouched and no archives are downloaded again. If installation is needed, it downloads the binary and matching CUDA DLL archives from the official release, verifies both SHA256 digests, stages and checks the package, then installs it. To return to LM Studio, choose `lmstudio` in **Переключить backend**.

CUDA 12 is used for the GTX 1080 Ti (Pascal SM 6.1); the CUDA 13 release is not used.

## 10. Структура проекта и runtime

Все Python-команды меню, TestGate и вспомогательных BAT запускаются через `core/python313/python.exe -B`. Системный Python пользователя может быть установлен, но проект его не обнаруживает и не использует. HF-зависимости изолированы в игнорируемом `.venv/hf`.


```text
qwen4-abl/
├── README.md
├── qwen4-menu.bat
├── testgate.bat
├── config/qwen4.psd1
├── core/
│   ├── common.ps1
│   ├── lifecycle.ps1
│   └── python313/          # committed embedded CPython 3.13.3 runtime
├── management/
│   ├── qwen4-menu.ps1
│   ├── server/
│   └── diagnostics/
├── testing/
│   ├── testgate.py          # orchestrator + per-run logs under tmp/testgate/
│   ├── run_tests.py         # offline/unit/integration suite
│   ├── smoke/
│   ├── acceptance/matrix/
│   ├── harness/
│   └── tests/
├── optimization/
│   └── baselines/
├── lab/dev1/
│   ├── lab.py
│   ├── v3_*.py
│   └── v4_matrix.py
├── integrations/opencode/
├── tools/model_download/
│   ├── hf_model.py
│   └── hf_cli.py
└── data/
    ├── state/
    ├── logs/
    ├── benchmarks/
    ├── secrets/
    └── dev1/
```

| Путь | Содержимое |
|---|---|
| `data/secrets/` | API keys; не передавать и не коммитить. |
| `data/state/` | PID, lock files и runtime state. |
| `data/logs/` | Логи управляемого сервера и диагностик. |
| `data/benchmarks/` | Результаты legacy benchmark/matrix. |
| `data/dev1/` | Host config, планы, corpora, прогоны, телеметрия и отчёты Dev1. |
| `.venv/hf/` | Изолированное окружение HF CLI на базе embedded Python; исключено из Git и source ZIP. |

`data/` содержит локальные runtime-данные и не является частью чистого исходного кода. `data/state/latest-log.txt` — локальный указатель на последний лог; он игнорируется и не должен переноситься как исходник.

## 11. Диагностика и безопасность

- Не запускайте две матрицы или два benchmark одновременно.
- Не запускайте live Dev1, пока занят production server, legacy matrix или защищённый порт.
- Не завершайте процессы по одному PID без проверки принадлежности проекту.
- Не обходите memory guard, telemetry guard или quality gate.
- Не изменяйте исторические baseline-файлы; новые результаты сохраняйте в новых run directories.
- После обновления backend повторите capability probe и создайте новый план.
- Если загрузка HF прервана, повторите то же действие в меню: Hugging Face Hub поддерживает возобновление из staging-каталога.

## 12. Лицензия

См. `LICENSE` проекта и лицензионные условия загружаемых моделей и внешнего программного обеспечения. Лицензии модели, LM Studio/Bionic и OpenCode регулируются их соответствующими правообладателями.
