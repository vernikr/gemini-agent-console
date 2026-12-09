# Технический дизайн: облачная консоль Gemini Managed Agent

**Статус:** принято; первичная реализация начата и опубликована отдельно.  
**Рабочее имя:** `gma` (Gemini Managed Agent Console).  
**Репозиторий:** [vernikr/gemini-agent-console](https://github.com/vernikr/gemini-agent-console), public; initial commit `0577741`, active-reattach increment `53c8422`.

## Текущий статус реализации — 2026-12-08

- Runtime обновлён на **Python 3.15.x** (`requires-python = ">=3.15,<3.16"`). Официальный Python 3.15.3 опубликован 8 декабря; реализация проверена на Python 3.15.2 и `google-genai 3.8.0` на Linux и macOS.
- Runtime — Python 3.15.x; на macOS для `3c28974` выполнялись `uv sync`, `pytest` (**29 passed**), `ruff 0.17.6 check`, `ruff format --check`. В текущем локальном checkout Python 3.15.2: **35 passed**, Ruff check/format-check успешны; `target-version = "py315"`. GitHub Actions для `e1a6e9a` прошёл. Запуски для `58149ca` и `6333c58` отменились до шагов из-за нехватки arm64 macOS runners; workflow переведён на `macos-15-intel` в `6943410`, и [run 48350812675](https://github.com/vernikr/gemini-agent-console/actions/runs/48350812675) успешно выполнил tests, Ruff lint и format-check.
- Есть первый рабочий срез: Textual chat, Gemini SDK gateway с `v1beta`, background Interactions, потоковый адаптер, ID-only SQLite, список/выбор/удаление Environments, продолжение завершённого разговора и удалённая отмена с ожиданием terminal status.
- **Live smoke и replay проверены** на выделенных disposable remote Environments: создание, background status, stream/text mapping, `completed`, отмена с подтверждением `cancelled`. После разрыва первого stream на text delta повторное подключение воспроизвело `interaction.created` и уже виденный текстовый префикс; in-memory фильтр подавил дубликат. Это best-effort, не exactly-once. Один предварительный replay-тест завис без текста; последующая отмена успешно подтверждена. Все четыре тестовых Interaction и три выделенные Environment удалены после terminal status; отсутствие Environment подтверждено. Transcript/prompt не сохранялись в SQLite; credential не отзывался и не ротировался.
- Обычные тесты работают только с fake clients; локальные файлы и prompt/output в SQLite не сохраняются.

## 1. Решение в двух словах

Сделать отдельную интерактивную TUI-утилиту, которая напрямую работает с Google Gemini Developer API. Она запускает и продолжает Managed Agent Interactions в удалённых Google environments, стримит события в терминал и умеет отменять активный Interaction. Локальный OpenCode-модельный вызов, OpenCode plugin, локальный worker HTTP-сервис и выбор папки проекта для этого не нужны.

**Рекомендуемый стек и начатая реализация — Python 3.15 + официальный `google-genai` + Textual.** Python 3.15 доступен в окружении пользователя; на 3.15.2 успешно прошли тесты и установка SDK/TUI, поэтому понижение до 3.13 не требуется. SDK закреплён через `uv.lock` (`google-genai 3.8.0`), а версия Managed Agents/Environments задаётся явно как `v1beta`. `Textual` даёт экраны, таблицы, ввод, клавиши и асинхронные workers поверх Rich; сеть не должна блокировать рендеринг. Для установки на Mac достаточно `uv tool install`; выпускать отдельный macOS-бинарник в первой версии не требуется.

В качестве главной community-наработки нужно использовать официальный Google CLI `gemini-api`: он уже знает Interactions API, команды управления environments, запуск/статус/отмену agent runs и потоковый вывод. Но это stateless/headless API-клиент, а не интерактивная chat-консоль. Его следует использовать как источник практик и проверки API-контрактов, а не запускать как subprocess и разбирать его текстовый вывод. [2](https://aistudio.google.com/docs/cli)

Если впоследствии окажется обязательным распространять один самодостаточный бинарник, разумная вторая версия — Go + официальный `google.golang.org/genai` и TUI на Bubble Tea v2. Это потребует переноса части проверенной Python-логики. [2](https://github.com/googleapis/go-genai) [5](https://charm.land/blog/v2/)

## 2. Термины Gemini API — важно не смешать состояния

- **Managed Agent / agent ID** — исполняемый Google harness, например текущий Antigravity preview. Для MVP можно закрепить один выбранный `agent_id`; не показывать выбор провайдера или модели.
- **Environment** — удалённая Linux-среда с файлами и установленными пакетами. Она не является историей чата.
- **Interaction** — отдельный ход пользователя и агента. Для продолжения диалога требуется `previous_interaction_id`. Статус `incomplete` означает завершённый, но неполный результат и не годится для chaining; `requires_continuation` требует opaque `continuation_token`, поддержку которого TUI пока не реализует и поэтому оставляет такой run unresolved. [Interactions API status reference](https://ai.google.dev/api/interactions-api#Resource:Interaction)
- **Локальная conversation-запись** — небольшой указатель в приложении: какой environment и какой последний Interaction относятся к конкретной беседе.

Environment и история разговора независимы. Для продолжения в том же контексте нужно отправлять **оба** значения — environment ID и ID предыдущего завершённого Interaction. Если передать только environment, файлы останутся, но беседа начнётся с чистой истории; если передать только предыдущий Interaction, историю можно продолжить в новом environment. [8](https://ai.google.dev/gemini-api/docs/managed-agents-quickstart)

Термин «новый агент в environment» в интерфейсе лучше разложить на две явные операции:

1. **Продолжить беседу** — тот же environment и `previous_interaction_id` последнего хода.
2. **Новая беседа в этом environment** — тот же environment, но без `previous_interaction_id`; cloud-файлы общие, chat history новая.

Отдельная сущность сохранённого/именованного Agent нужна только если позже понадобится несколько разных системных инструкций или профилей. Для MVP она не обязательна.

## 3. Предлагаемый UX

При запуске `gma` показывать стартовый экран:

- **Continue** — возобновить последнюю известную беседу;
- **Environments** — посмотреть облачные среды и выбрать действие;
- **New environment + chat** — отправить первый prompt и создать новую среду;
- **Attach to existing environment** — продолжить известный cloud workspace.

В чате: прокручиваемая история, Markdown-ответы, статус текущего шага, таймер, поле ввода и клавиши управления. Первые команды:

```text
:env                 список environments
:env use <id>        выбрать environment
:new                 новый environment и новая беседа
:new-chat            новая беседа в выбранном environment
:continue            продолжить последнюю беседу
:cancel              отменить активный Interaction
:delete-env <id>     удалить environment с подтверждением
:help
```

`Ctrl-C` во время выполнения означает «отправить отмену в Google и дождаться подтверждения», а не просто закрыть процесс. В простое `Ctrl-C`/`Ctrl-D` закрывает консоль. После разрыва сети или перезапуска утилита должна уметь повторно подключиться к известному Interaction.

Экран environments должен показывать как минимум ID, статус, размер, число файлов и время последнего доступа. `size_bytes` и `file_count` входят в метаданные Environment API, так что для общей таблицы не нужно рекурсивно обходить удалённые файлы. [1](https://ai.google.dev/api/environments)

Удаление — destructive action: показать ID, размер и количество файлов, попросить подтвердить вводом короткой части ID, затем вызвать API. Если локальная запись знает об активном Interaction в этой среде, сначала предупредить и предложить отменить его.

## 4. Архитектура

```text
┌─────────────────────────────────────────────────────┐
│ gma TUI (Textual)                                    │
│ chat transcript · environment table · input · keys   │
└──────────────────┬───────────────────┬──────────────┘
                   │ use cases         │ local metadata
┌──────────────────▼─────────┐   ┌─────▼────────────────┐
│ ConversationService         │   │ SQLite app state     │
│ start / continue / cancel   │   │ env ↔ session ↔ IDs  │
│ attach / reconnect / delete │   │ no project files     │
└──────────────────┬─────────┘   └──────────────────────┘
                   │
┌──────────────────▼──────────────────────────────────┐
│ GeminiGateway — единственная сеть приложения         │
│ google-genai · fixed Gemini API host · Interactions  │
└──────────────────┬──────────────────────────────────┘
                   │ HTTPS / SSE
                   ▼
      generativelanguage.googleapis.com
      Interactions API + Environments API
```

### Модули

1. **`ui/` — Textual app.** Виджеты чата, среды, confirmation, command palette, горячие клавиши. Не вызывает SDK напрямую.
2. **`application/` — use cases.** `StartConversation`, `ContinueConversation`, `NewChatInEnvironment`, `CancelInteraction`, `ListEnvironments`, `DeleteEnvironment`, `ReconnectActive`.
3. **`gemini/` — Gateway.** Узкий интерфейс к официальному SDK: `interactions.create/get/cancel`, `environments.list/get/delete`, при необходимости `environments.create`. Внутри изолировать особенности preview-схемы, статусы и SSE.
4. **`store/` — SQLite.** Локально хранить только идентификаторы и состояние подключения, а не рабочие файлы, полный текст промптов или результаты.
5. **`auth/` — macOS Keychain.** Читать Gemini API key из Keychain (можно переиспользовать существующий `keychain.py`) либо из `GEMINI_API_KEY` для запуска из shell/CI. Никогда не писать ключ в логи.

### Один endpoint

Для Managed Agents и Environments использовать фиксированный Gemini Developer API origin `https://generativelanguage.googleapis.com` и явно закреплённую API-версию `v1beta`. Не давать пользователю менять `base_url`, provider или API key на уровне каждого запроса. Это важно: актуальные SDK по умолчанию используют `v1`, а Managed Agents/Environments относятся к beta-поверхности; версия должна быть выставлена явно. [6](https://ai.google.dev/gemini-api/docs/api-versions)

## 5. Поток запуска, продолжения и остановки

### Новый environment

1. UI получает текст пользователя.
2. Перед сетью записывает локальный intent `creating`, чтобы аварийный выход не приводил к автоматическому повтору POST.
3. Вызывает `interactions.create` с закреплённым `agent`, `environment="remote"`, `background=true`, `store=true`.
4. Сохраняет полученные `interaction_id` и `environment_id` в SQLite.
5. Подключается к `interactions.get(id, stream=true)` и передаёт typed SSE events в UI.

### Продолжение

Для известной беседы вызвать новый Interaction с текстом пользователя, `environment=<env_id>` и `previous_interaction_id=<last_completed_interaction_id>`. Не разрешать второй параллельный ход в одной беседе до терминального статуса предыдущего: API не принимает chained turn поверх активного Interaction. [6](https://ai.google.dev/gemini-api/docs/background-execution)

### Потоковый рендеринг

Interactions API выдаёт `step.start`, `step.delta`, `step.stop` и `interaction.completed`; у step могут быть текстовые дельты, вызовы инструментов и другие типы. Это позволяет показывать в консоли живой статус, действия и доступный текст, а не только финальный output. [5](https://ai.google.dev/gemini-api/docs/streaming) [8](https://ai.google.dev/gemini-api/docs/managed-agents-quickstart)

Рендерить безопасный, понятный trace: «подготовка», «запуск кода», «поиск», «ответ агента», elapsed time. Не показывать `thought_signature` и не пытаться выдавать внутренние reasoning-шаги за обычный чат. Если API предоставляет `thought_summary`, его показ должен быть отдельной настройкой, выключенной по умолчанию.

Для долгих run лучше создавать background Interaction и держать его ID до подключения потока: это позволяет вызвать cancel и восстановиться после закрытия TUI. Для SSE применять reconnect и дедупликацию/перерисовку уже увиденных шагов; для Managed Agent reconnect может повторно прислать ранние события, поэтому не предполагать наличие надёжного курсора, пока его не подтвердит контракт используемой версии API.

### Отмена

После получения `interaction_id` `Ctrl-C` вызывает `interactions.cancel(id)`, затем TUI продолжает читать статус до `cancelled` либо другого терминального состояния. Кнопка/shortcut не должна просто убивать локальный network task: серверный агент может продолжить работу, если отмена не дошла. Background Interactions поддерживают cancel; обновление статуса после отмены может быть не мгновенным. [6](https://ai.google.dev/gemini-api/docs/background-execution)

### Неоднозначный create

**Не повторять автоматически POST на создание Interaction, если запрос ушёл, но ответ потерялся**: один prompt может запуститься дважды или разветвить историю. В `v1beta` reference перечислены `create`, `get` по ID, `cancel` по ID и `delete` по ID; endpoint для list/search Interactions не указан. Поэтому без возвращённого ID автоматическое reconciliation невозможно: TUI помечает запись `outcome_unknown`, запрещает следующий ход в этой беседе и просит вручную проверить Gemini activity. [Interactions API reference](https://ai.google.dev/api/interactions-api)

## 6. Локальное состояние без локальной рабочей папки

Environments можно перечислить через API, но Interaction IDs, нужные для восстановления conversation-chain, приложение должно помнить само. Текущий Interactions API reference документирует create/get-by-ID/cancel-by-ID/delete-by-ID, но не list/search Interactions; не следует рассчитывать на получение всех бесед для среды без подтверждённого API. Поэтому минимальная локальная БД нужна для указателей, а потерянный create ID требует ручной проверки Gemini activity.

Минимальные таблицы:

```text
conversations(id, label, environment_id, agent_id, last_interaction_id,
              last_status, created_at, updated_at)
interactions(id, conversation_id, previous_id, status, started_at,
             completed_at, last_event_id_nullable)
```

Не сохранять содержимое macOS-папок: приложение вообще не читает CWD, не показывает file picker, не поддерживает `@file`, attachments, shell или Git. По умолчанию не сохранять локально и полный prompt/output; при выборе беседы подтягивать известные Interaction IDs через Google API. Приложение хранит в `~/Library/Application Support/gma/` только собственные metadata/SQLite и настройки; Gemini key хранится в Keychain. Это не workspace проекта и не доступ агента к Mac FS.

Если запрет касается **вообще любого** локального состояния, остаётся только вручную передавать environment ID и последний Interaction ID при каждом запуске. Это ухудшает список бесед и восстановление после перезапуска. Дополнительное облачное хранилище для индексирования противоречило бы требованию «только Gemini API».

## 7. Стек и зависимости — рекомендованный MVP

| Область | Выбор | Причина |
|---|---|---|
| Runtime | Python 3.15.x + `uv` | Требование проекта `>=3.15,<3.16`; тесты прошли на 3.15.2 в Linux и macOS. |
| Gemini | `google-genai==3.8.0` в `uv.lock`; API version `v1beta` | Официальный SDK; `interactions.get` имеет `stream` и `last_event_id`, а создание Interaction в приложении выполняется без повторных POST retries. |
| TUI | `textual==8.2.8` в текущем `uv.lock` | Готовые input, таблицы, viewport, клавиши и async workers; подходит для выбора/управления Environments и живого чата. [1](https://github.com/textualize/textual) [2](https://github.com/Textualize/textual/blob/main/docs/guide/workers.md) |
| Rendering | Rich через Textual | Markdown, панели, цвета, таблицы; не писать ANSI-рендерер вручную. |
| Локальная metadata | `sqlite3` из стандартной библиотеки | Не требует отдельной DB-сервисы; достаточно для ID-индекса и безопасного восстановления. |
| Secret | macOS Keychain через текущий helper | Не записывать API key в репозиторий или историю shell. |
| Тесты | `pytest` + текущие fake-client тесты + Textual Pilot | Проверять API/state/UI без платных live-запросов. |

Первая версия может быть одним Python console entry point `gma` в текущем `pyproject.toml`. Не добавлять FastAPI, loopback server, DBOS, отдельный LaunchAgent и локальный API token: для интерактивной сессии TUI сам подписан на облачный Interaction, а после отключения работу продолжает Google background execution.

## 8. Что взять у сообщества и что оставить от проекта

### Переиспользовать

- Официальный `gemini-api` как reference по правильным запросам `agent run/status/cancel`, environments и stream/status; он уже показывает, что нужен отдельный интерактивный слой, поскольку сам задуман как stateless CLI для shell/agents, а не chat-программа. [2](https://aistudio.google.com/docs/cli)
- Официальный Google GenAI SDK вместо самописного HTTP/SSE клиента.
- Textual/Rich вместо собственного терминального движка.
- Из текущего проекта: `ManagedAgentClient`, Keychain helper, нормализацию Google errors, обработку quota/storage ошибок, правила «не повторять неоднозначный create», тесты chained follow-up с тем же Environment. Текущий `workflow.py` можно использовать как источник проверенных state transitions, но не переносить целиком DBOS-многоэтапную оркестрацию.

### Не использовать как основу

- Обычный Google `gemini-cli` — это локальный coding-agent/harness; он не соответствует требованию без доступа к Mac filesystem.
- Текущий OpenCode plugin/loopback API — нужен был только для OpenCode-команд; он добавил бы лишний локальный endpoint и не нужен для отдельного клиента.
- Слепой запуск `gemini-api` как внешнего subprocess с парсингом stdout — формат команд и вывода меняется, а беседы и session pointers всё равно пришлось бы реализовывать отдельно.

## 9. Нефункциональные требования и ограничения API

1. **Только облачное выполнение.** Локальный процесс — UI/API-клиент; файлы, shell и инструменты агента остаются в Google environment. Не предлагать `cwd`, Git, local upload/download в MVP.
2. **Один API origin.** UI не принимает альтернативные LLM endpoints. Отдельно помнить: это ограничивает соединения самой утилиты; сетевой egress облачного агента — другая настройка. Managed environment может иметь внешнюю сеть; если нужно запретить её тоже, задавать network allowlist/disabled при создании environment, понимая, что это ограничит поиск и доступ агента к сторонним доменам. [3](https://ai.google.dev/gemini-api/docs/agent-environment)
3. **Хранение Google ограничено.** Default Interactions retention зависит от тарифа (в документации указано 1 день для Free и 55 дней для Paid); environment может истечь после периода бездействия (документация указывает 7 дней). Предупреждать перед удалением и показывать last-accessed; не обещать бесконечное хранение. [1](https://ai.google.dev/gemini-api/docs/interactions-overview) [3](https://ai.google.dev/gemini-api/docs/agent-environment)
4. **Квоты асинхронны.** При background create начальный ответ `in_progress` не доказывает успех. Дождаться terminal status и разобрать `interaction.errors`; 429/quota может проявиться позднее. Не повторять create автоматически. [6](https://ai.google.dev/gemini-api/docs/background-execution)
5. **Environment storage.** Использовать API-поля `size_bytes`/`file_count`; показать сумму по странице/всем страницам. Их фактическое значение — оценка Google API, не собственный подсчёт на Mac. [1](https://ai.google.dev/api/environments)
6. **Никаких ложных процентов.** Если API не сообщает измеримый прогресс, показывать indeterminate spinner, состояние/шаг, длительность, а не придуманную progress bar.

## 10. Этапы реализации

### P0 — SDK/API spike (частично выполнен)

- Подтверждено статически на `google-genai 3.8.0` под Python 3.15.2: SDK предоставляет `interactions.get(id, stream=True, last_event_id=...)`, `cancel`, и paginated Environments list; `v1beta` закреплён явно.
- По официальной документации Managed Agent stream пока не выдаёт event-ID cursor, а reconnect начинает воспроизведение с `interaction.created`.
- Fake fixtures покрывают основные event-типы и фильтруют `thought_signature`; **live Managed Agent SSE и event mapping ещё не подтверждены**.
- До запроса Gemini API на реальном environment нужен отдельный безопасный test prompt и согласованное тестовое окружение.

### P1 — первый рабочий chat console (реализован без live API-проверки)

- Textual chat, ввод/Markdown, stream adapter/status, новый remote Environment, продолжение только завершённого Interaction, удалённая отмена.
- App SQLite со связью conversation ↔ environment ↔ interaction IDs; prompt/output и cloud-файлы не сохраняются локально.
- Без выбора папки, локальных файлов и OpenCode.

### P2 — recovery/hardening (в процессе)

- Реализованы paginated Environment list + API size/file count/last access, `use`, new chat in env и подтверждённый delete.
- `/continue` умеет получить сохранённый активный Interaction по ID и заново подключить stream; отмена блокирует удаление Environment с известным незавершённым run. `/conversations` показывает полные ID для выбора и восстановления записи.
- Статус `incomplete` обрабатывается как terminal, но не chainable; `requires_continuation` объясняется явно, не открывает stream и блокирует следующий ход и удаление Environment, пока console не поддерживает opaque continuation token.
- Временный dedupe-cache хранит только уже показанный текст Interaction в памяти процесса, чтобы сравнить replay-префикс с новым потоком; он не попадает в SQLite. После перезапуска UI-предыдущего transcript нет, и replay показывается один раз.
- Fixture-тест подтверждает, что reconnect replay с начала не повторяет уже показанный текст, даже когда дельты разбиты на другие границы; суффикс, которого не было до разрыва, добавляется один раз, а финальный snapshot не дублирует stream. Кеш дедупликации существует только в памяти процесса и не сохраняет transcript в SQLite.
- Осталось проверить reattach/replay на реальном Managed Agent. Официальная документация сообщает, что Managed Agent stream пока не выдаёт `event_id` cursor и при reconnect replay начинается с `interaction.created`; без cursor/ID-подтверждений это best-effort дедупликация префикса, а не exactly-once гарантия. Live smoke test требует явного согласования и выбранного disposable Environment.
- `outcome_unknown` и блокировка auto-resubmit реализованы и покрыты TUI-тестом. У `v1beta` Interactions API reference нет list/search endpoint, поэтому автоматический поиск run без ID не поддерживается; документированная безопасная процедура — вручную проверить Gemini activity и не повторять prompt до выяснения результата.

### P3 — hardening/release

- Textual Pilot tests, error/429 handling, macOS Keychain tests, UX tests на реальном Intel Mac.
- `uv tool install` и shell completion; при отдельном требовании — исследовать сборку PyInstaller либо отдельно портировать на Go.

## 11. Рекомендуемые критерии готовности

- TUI видит реальный поток Managed Agent events и вывод текста без второго OpenCode-модельного вызова.
- `Ctrl-C` отменяет облачный Interaction и UI показывает подтверждённый terminal status.
- Environment list показывает API-размер и число файлов; delete всегда требует отдельного подтверждения.
- Continue передаёт и Environment ID, и последний завершённый Interaction ID; `new-chat` передаёт только Environment ID.
- После закрытия TUI активный background run остаётся на стороне Google и восстанавливается по сохранённому Interaction ID.
- Ни один тест в обычном CI не вызывает платный Gemini API; локальная файловая система проекта не читается и не сканируется.
