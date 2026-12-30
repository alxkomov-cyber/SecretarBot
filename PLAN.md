# KomovSecretarBot — Version 2: ТЗ и журнал

> **Файл — источник правды.** Открыв новый чат по проекту, прочитай его целиком до начала работы: здесь контекст, выбранное направление, пошаговый план с приоритетами и журнал.
>
> **Все файлы Version 2 живут в папке `Version2/`.** Исходный код в корне проекта не переписывать и не удалять.

## Пульт — текущее состояние

| Параметр | Значение |
|---|---|
| Текущий этап | ЭТАП 4 — «Помощник» (P3) — ЗАВЕРШЁН; все этапы 0–4 выполнены |
| Последний завершённый шаг | 4.6 — Метрики и CI (359 тестов OK, `py_compile` OK) |
| Следующий шаг | Планом не предусмотрен: все шаги 0.1–4.6 закрыты (открытых шагов нет) |
| Обновлено | 2026-12-30 |

## Как вести этот файл (протокол для агента)

1. Перед началом: прочитай файл целиком — контекст, направление, план, журнал — чтобы понять, где мы остановились.
2. Найди первый по порядку незавершённый шаг (порядок приоритета: P0 → P1 → P2 → P3). Не перескакивай через открытые шаги.
3. Обнови «Следующий шаг» в пульте.
4. Выполни шаг: код, тесты, проверки.
5. Проверь результат по критериям приёмки. Не помечай `[x]` без реальной проверки.
6. Отметь критерии `[x]`, обнови «Последний завершённый шаг» и «Следующий шаг», добавь строку в «Журнал» (дата, шаг, что сделано, результат проверки).
7. Если шаг заблокирован (внешняя причина, нужно решение пользователя) — пометь `[!]` и запиши причину и то, что нужно для продолжения.
8. Не удаляй историю и не переписывай готовые шаги. Неудачный шаг остаётся открытым; в журнале фиксируется `[!]` и причина.

## Контекст проекта

Telegram-бот «секретарь»: голосовое сообщение → whisper (транскрибация) → LLM (Groq, по умолчанию openai/gpt-oss-120b) → намерение → Notion (задачи / знания). Два фоновых агента: «Дворник» (перенос просроченных задач, архивация Done старше 7 дней) и «Аналитик» (кластеризация необработанных заметок → статьи знаний).

### Исходный стан (корень проекта) — зафиксированные проблемы

1. **Знания путаются и не находятся**: поиск работает только по заголовкам задач; поиск по знаниям не подключён (запрос всегда в `NOTION_DB_ID`), статьи знаний write-only. Фильтр `rich_text.contains` применён к title-свойству — Notion отклоняет запрос, ошибка молча превращается в «Ничего не найдено».
2. **Сырьё теряется**: полный транскрипт сохраняется только при отсутствии `details`; длинный текст обрезается до 2000 символов в одном абзаце.
3. **Связи отсутствуют**: одна односторонняя связь «Источники»; Аналитик каждый день создаёт дубли статей; у заметок нет связей между собой.
4. **БД не администрируется**: одна таблица смешивает задачи/идеи/покупки; теги и категории — свободные строки от LLM; имена свойств захардкожены; словаря тегов нет.
5. **Надёжность**: синхронные вызовы в async-хендлерах блокируют event loop; молчаливые `except:`; fail-open доступ; нет ветки unknown intent; таймзоны смешаны (`utcnow()` + локальное время + scheduler); зависимости не закреплены; нет README/тестов/`.env.example`; `google-generativeai` не используется.

## Выбранное направление — Вариант B

**Notion — витрина и место ручного редактирования; SQLite/свой слой — операционный движок (сырьё, связи, индекс поиска).**

Принципы:
- LLM предлагает и классифицирует; структура заполняется детерминированным кодом.
- Сырьё неизменяемо и всегда хранится.
- Один вход (Inbox) → triage → типизированная запись.
- Словари категорий/тегов/типов связей — данные, а не строки в промпте.
- Notion — интерфейс для глаз, не движок поиска и связей.

## Этапы и приоритеты

| # | Название | Приоритет | Что даёт | Зависит от |
|---|---|---|---|---|
| 0 | «Гигиена» | P0 | Надёжность, логирование, исправление системных багов, фиксация зависимостей | — |
| 1 | «Входящие и текст» | P1 | Сырьё неизменяемо, текстовый захват, подтверждение/отмена, triage-контракт | Этап 0 |
| 2 | «Поиск» | P1 | Находимость: гибридный поиск по телу, ответы с цитатами, фильтры | Этап 1 |
| 3 | «Знания» | P2 | Дедупликация, сироты, типизированные связи, review-очередь | Этап 2 |
| 4 | «Помощник» | P3 | Проекты, дайджесты, напоминания, админ-экран | Этап 3 |

---

## Этап 0 — «Гигиена» (P0) — ЗАВЕРШЁН

Цель: перенести поведение исходного кода в `Version2/` и устранить системные баги надёжности. Внешнее поведение (кнопки, отчёты, расписание) не менять.

### 0.1 Каркас Version 2
- [x] Папка `Version2/` со структурой: `main.py`, `prompts.py`, `config.py`, `services/`, `agents/`, `tests/`
- [x] Код компилируется: `python -m py_compile`
- [x] `PLAN.md` зафиксирован

### 0.2 Fail-closed доступ
- [x] `is_allowed` возвращает `False`, если `ALLOWED_USER_ID` не задан (а не `True`)
- [x] При старте вызывается `config.validate_config()`; при проблемах — понятные сообщения и выход
- [x] Отказы в доступе пишутся в лог

### 0.3 Единые таймзоны
- [x] `config.TIMEZONE` через `zoneinfo` (по умолчанию `Europe/Moscow`)
- [x] `config.now()` / `config.today_str()` — единственный источник дат
- [x] Убраны `utcnow()` и смешение локального времени с UTC
- [x] В промпте — русские дни недели

### 0.4 Не блокировать event loop
- [x] Все синхронные вызовы в async-хендлерах обёрнуты в `asyncio.to_thread`
- [x] `services/voice.py`: синхронный Groq — в соседнем потоке; временный файл через `tempfile` + удаление в `finally`

### 0.5 Надёжный Notion-клиент (`services/notion.py`)
- [x] Единый слой `_request`: проверка статусов, исключение `NotionAPIError`
- [x] Ретраи 429/5xx и сетевых ошибок (с `Retry-After`, до 3 попыток)
- [x] Пагинация query-запросов (`has_more`) и чтения блоков
- [x] Рекурсивное чтение вложенных блоков страницы
- [x] Запись длинного текста несколькими абзацами (лимит 2000 символов), без обрезки
- [x] Фильтр текстового поиска исправлен (`title.contains` вместо `rich_text`)
- [x] Убрана зависимость `notion-client` — один requests-слой

### 0.6 Логирование
- [x] `logging` вместо `print`; `LOG_LEVEL` из env
- [x] Ошибки логируются с контекстом; секреты не логируются

### 0.7 Обработка неизвестных intent и ошибок
- [x] В `handle_voice` есть ветка `error` и ветка `else` (неизвестный intent)
- [x] Статус-сообщение всегда обновляется (не зависает на «🧠 Анализ...»)
- [x] Пользователь получает понятное сообщение при ошибке Notion / LLM / транскрибации

### 0.8 Зависимости и документация
- [x] `requirements.txt` с точными версиями; убран `google-generativeai`, добавлен `tzdata`
- [x] `.env.example` — шаблон с комментариями
- [x] `.gitignore` — `.env`, `__pycache__`, venv, логи, `data/`
- [x] `README.md` — что это, как запустить, как тестировать, ссылка на `PLAN.md`

### 0.9 Верификация этапа 0
- [x] Тесты зелёные: `python -m unittest discover -s tests -v` (30 тестов, OK)
- [x] Все шаги 0.1–0.8 помечены `[x]`
- [x] Пульт обновлён, журнал заполнен

---

## Этап 1 — «Входящие и текст» (P1)

Цель: сырьё не теряется, текстовый захват работает, пользователь может подтвердить или отменить запись.

### 1.1 Inbox: неизменяемый `InboxItem` в SQLite — ЗАВЕРШЁН
- [x] `core/storage.py`: SQLite `data/assistant.db` (путь `ASSISTANT_DB_PATH`), миграции по `PRAGMA user_version`, WAL
- [x] `core/inbox.py`: `InboxItem` (id, created_at UTC, source, text, status), `add_item` / `get_item` / `list_items` / `set_status` / `count_items`
- [x] Сырьё неизменяемо: frozen-dataclass + триггер БД на UPDATE полей id / created_at / source / raw_text
- [x] Полный текст сохраняется без обрезки (проверено на тексте > 10 000 символов)
- [x] Путь БД настраивается: `ASSISTANT_DB_PATH` (по умолчанию `Version2/data/assistant.db`)
- [x] Тесты `tests/test_inbox.py` (8 тестов) зелёные

### 1.2 Текстовый захват — ЗАВЕРШЁН
- [x] Любые текстовые сообщения (не кнопки, не `/команды`) → `InboxItem` (source `text`)
- [x] Пересланные сообщения сохраняют источник (`forward`; проверка `forward_origin` / `forward_date`)
- [x] `handle_voice` сохраняет полный транскрипт в Inbox (`source=voice`) до вызова LLM
- [x] Пустой/пробельный текст не сохраняется; ошибка БД не роняет хендлер (сообщение пользователю + лог)
- [x] Тесты `tests/test_capture.py` (6 тестов) зелёные

### 1.3 Подтверждение и отмена — ЗАВЕРШЁН
- [x] Карточка «что создано» с инлайн-кнопками «Открыть» (URL) и «Отменить» (callback `undo:<op_id>`)
- [x] Undo последней операции: журнал операций в SQLite (миграция v2, таблица `operations`), `core/operations.py`
- [x] Отмена создания задач — архивация страниц в Notion (`archive_page`); отмена смены статуса — возврат предыдущего статуса (`change_task_status`)
- [x] Команда `/undo` для последней активной операции; повторное нажатие «Отменить» идемпотентно
- [x] Тесты `tests/test_operations.py` (6) и `tests/test_undo.py` (7) зелёные

### 1.4 Triage-контракт — ЗАВЕРШЁН
- [x] Контракт: kind (task / note / idea / link / event), title, details, date, category, tags, project, links (кандидаты связей), confidence
- [x] Словарь: `vocabulary.json` + `core/vocabulary.py` (категории и теги — данные, а не строки в промпте; словарь используется в промпте и валидации)
- [x] Валидация по схеме: `core/triage.py` (нормализация kind/даты/категории/тегов/ссылок, клампинг confidence; неизвестный kind → task + низкая уверенность)
- [x] Низкая уверенность (< 0.6, `TRIAGE_CONFIDENCE_THRESHOLD`) → запись в `pending_triage` (миграция v3) и вопрос кнопками «Задача / Заметка / Идея / Ссылка / Событие»; callback создаёт запись и карточку «Открыть» / «Отменить»
- [x] Общий конвейер: голос и текст → Inbox → LLM → валидация triage → запись или уточнение
- [x] Тесты `tests/test_triage.py` (18) и `tests/test_triage_flow.py` (6) зелёные

### 1.5 Проверка схемы Notion на старте — ЗАВЕРШЁН
- [x] `notion.validate_database_schema` / `notion.check_schemas`: проверка свойств и их типов для базы задач и (если задана) базы знаний
- [x] При старте (`main._check_notion_schema`): предупреждения в лог и тихое уведомление владельцу; запуск не падает при ошибке проверки
- [x] Тесты `tests/test_schema_check.py` (8) зелёные

- [x] 1.1 · [x] 1.2 · [x] 1.3 · [x] 1.4 · [x] 1.5

## Этап 2 — «Поиск» (P1)

Цель: записанное всегда находится.

### 2.1 SQLite FTS5 (BM25): индекс по телу страниц и синхронизация — ЗАВЕРШЁН
- [x] Миграция v4: `search_documents`, `search_fts` (FTS5, unicode61), `search_sync_state`
- [x] `core/search_index.py`: `index_document` / `get_document` / `remove_document` / `remove_missing`, BM25-поиск (`search`, веса title/body/meta, сниппеты, фильтр по БД), состояние синхронизации
- [x] `core/search_sync.py`: инкрементальная синхронизация по `last_edited_time` (тело читается только для новых/изменённых страниц; архивные и исчезнувшие удаляются), отчёт, CLI `python -m core.search_sync`
- [x] Notion-хелперы `extract_page_title` / `extract_properties_text`
- [x] `main.py`: синхронизация по расписанию (04:45) и досинхронизация через 10 секунд после старта
- [x] Тесты `tests/test_search_index.py` (16) зелёные

### 2.2 Гибридный поиск — ЗАВЕРШЁН
- [x] Нормализация русского текста: `core/textnorm.py` (токены, ё→е, стеммер; pymorphy3 используется, если установлен)
- [x] Эмбеддинги: `core/embeddings.py` — локальный детерминированный хеш-эмбеддер (слова + стемы + триграммы, L2-нормировка, косинус), без сети и новых зависимостей; протокол `Embedder` для подмены на семантическую модель
- [x] Миграция v5: `search_fts_norm` (FTS5 по стемам), `search_embeddings` (BLOB-векторы)
- [x] `search_index`: `search_stemmed`, `rank_by_embedding`, `ensure_derived_index` (достраивает стемы/эмбеддинги для документов, проиндексированных до 2.2)
- [x] `core/hybrid_search.py`: RRF-слияние BM25 (точные формы) + BM25 по стемам + косинус эмбеддингов, топ-N, сниппеты
- [x] Тесты `tests/test_hybrid_search.py` (22) зелёные

### 2.3 Ответы по базе — ЗАВЕРШЁН
- [x] `core/qa.py`: `answer_question` (гибридный поиск → топ-N фрагментов → LLM), `build_context`, `format_answer` (нумерованные источники со ссылками)
- [x] «Не знаю» без выдумок: нет результатов, LLM вернул маркер «НЕ ЗНАЮ» или пустой ответ → `UNKNOWN_ANSWER`; если ничего не найдено, LLM не вызывается
- [x] `services/llm.py`: `answer_with_context(query, context)` — ответ строго по фрагментам с цитатами [1], [2]
- [x] `main.py`: ветка `search_knowledge` переведена на `qa.answer_question` (старый поиск по title в Notion больше не используется); промпт: `query_text` — 1–3 слова в начальной форме
- [x] Тесты `tests/test_qa.py` (9) зелёные

### 2.4 Поиск по задачам — ЗАВЕРШЁН
- [x] Миграция v6: `task_index` (page_id, database_id, title, status, category, tags_json, project, due_date, url, last_edited_time, indexed_at)
- [x] `core/task_search.py`: `refresh_from_pages` (из страниц Notion при синхронизации), `search_tasks` с фильтрами status / tags (AND, без регистра) / project / due_after–due_before (включительно) / query (title+project+tags), сортировка по дате (без даты — в конце), лимит
- [x] Done/Archived по умолчанию исключены из «планов» (`include_done=True` — показать все)
- [x] `search_sync`: после синхронизации базы задач обновляет `task_index` (исчезнувшие/архивные удаляются)
- [x] `main.py`: ветка `search_calendar` переведена на `task_search` (фильтры из LLM: status, tags, project, due_after/due_before, query_text); старый `notion.search_advanced` для планов не используется
- [x] Промпт: `search_calendar` с фильтрами и полями JSON
- [x] Тесты `tests/test_task_search.py` (14) зелёные

### 2.5 Поиск по обеим БД и телу страниц — ЗАВЕРШЁН
- [x] Синхронизация индексирует обе базы: задачи (`NOTION_DB_ID`) и знания (`KNOWLEDGE_DB_ID`)
- [x] Гибридный поиск без `database_id` идёт по обеим БД; `database_id` ограничивает выборку
- [x] Поиск по телу страниц (не только по заголовкам и свойствам) — для задач и знаний
- [x] `qa.answer_question` собирает источники из обеих баз
- [x] Тесты `tests/test_search_both_dbs.py` (6) зелёные

- [x] 2.1 · [x] 2.2 · [x] 2.3 · [x] 2.4 · [x] 2.5

## Этап 3 — «Знания» (P2) — ЗАВЕРШЁН

Цель: знания связаны и не плодятся дубли.

### 3.1 Схема «Знания» — ЗАВЕРШЁН
- [x] `core/knowledge.py`: тип (Статья / Заметка / Идея / Ссылка / Сводка), статус (Черновик / Актуально / Устарело / Архив), тезис в заголовке, проект, источники, нормализация синонимов
- [x] Тело блоками: `KnowledgeBlock` (заголовки, абзацы, списки, цитата, код), `parse_blocks` / `blocks_to_text` / `blocks_from_dicts` / `blocks_from_notion`, разбиение длинного текста для Notion
- [x] Словарь тегов: теги знания фильтруются через `core.vocabulary` (`validate_knowledge`)
- [x] Двусторонние связи: миграция v7 `knowledge_relations` (одна запись — чтение в обе стороны, идемпотентно, типы связей), `add_relation` / `remove_relation` / `list_relations` / `related_ids`
- [x] Операционный слой SQLite: миграция v7 `knowledge_items` (`refresh_from_pages`, `update_body`, `get_item`, `list_items`, `count_items`, `set_status`)
- [x] Notion: новая схема `KNOWLEDGE_REQUIRED_PROPERTIES` (Тезис / Тип / Статус / Теги / Связи / Проект / Источник), проверка двусторонней связи `dual_property`, `create_knowledge_record` с блоками и связями, `get_page_blocks`, `set_page_relations`
- [x] Синхронизация знаний (`core/search_sync.py`): `knowledge.refresh_from_pages` + `update_body` для базы знаний
- [x] Тесты `tests/test_knowledge.py` (25) и обновлённый `tests/test_schema_check.py` зелёные; всего 182 OK; `py_compile` OK

### 3.2 Словари категорий/тегов/типов связей — конфиг; админ-команда `/vocab` — ЗАВЕРШЁН
- [x] Словари категорий/тегов/типов связей — конфиг: `vocabulary.json` (+ `relation_types`), `core/vocabulary.py` (`Vocabulary.relation_types`, `load_vocabulary`, `save_vocabulary`, `add_entry`, `remove_entry`, `format_vocabulary`)
- [x] Админ-команда `/vocab` в `main.py`: просмотр словаря, `/vocab add|remove <категория|тег|связь> <значение>`, атомарная запись JSON, только владелец; зарегистрирована в `CommandHandler` и меню команд
- [x] `core/knowledge.py`: типы связей проверяются по словарю (`resolve_relation_type(..., vocabulary)`, `add_relation(..., vocabulary=...)`), добавлен тип «основано» из конфига
- [x] Тесты `tests/test_vocabulary.py` (15) зелёные; всего 197 OK; `py_compile` OK

### 3.3 Дедупликация: поиск похожих перед созданием; обновление/слияние вместо дубля — ЗАВЕРШЁН
- [x] Поиск похожих перед созданием: `core/dedup.py` (`find_duplicates`: косинус эмбеддингов + стемы тезиса + общие источники/теги; решения `create` / `review` / `merge`; архивные исключены)
- [x] Обновление/слияние вместо дубля: `merge_draft` (теги/источники — объединение, новые блоки — в конец без повторов, статус «Устарело» → «Актуально»), `save_draft` (Notion `update_knowledge_record` + локальный `knowledge.update_item`; иначе `create_knowledge_page` + `knowledge.upsert_item`)
- [x] `core/knowledge.py`: `upsert_item` / `update_item`; `services/notion.py`: `create_knowledge_page`, `update_knowledge_record` (PATCH свойств + дописывание блоков)
- [x] Тесты `tests/test_dedup.py` (13) зелёные; всего 210 OK; `py_compile` OK

### 3.4 Связывание: кандидаты (эмбеддинги + сущности + теги) → LLM подтверждает → типизированные связи — ЗАВЕРШЁН
- [x] Кандидаты связей: `core/linking.py` (`find_link_candidates`: эмбеддинги + сущности-имена собственные/проект + общие теги + источники + стемы тезиса; self/архив/уже связанные исключены; score и причины)
- [x] Подтверждение LLM: `llm.confirm_knowledge_links` (JSON `links`), `parse_link_response` (только кандидаты, `confirm`, тип связи из словаря, порог уверенности, дедупликация), `apply_links` (SQLite `knowledge.add_relation` + зеркало Notion `set_page_relations`, ошибка Notion не теряет локальную связь)
- [x] Полный цикл: `link_knowledge_item` (кандидаты → LLM → типизированные связи)
- [x] Тесты `tests/test_linking.py` (15) зелёные; всего 225 OK; `py_compile` OK

### 3.5 «Аналитик» v2: идемпотентный, обрабатывает все необработанные заметки, журнал действий — ЗАВЕРШЁН
- [x] Идемпотентность и все необработанные заметки: `agents/analyst.py` (`get_unprocessed_ideas(days_limit=None)` — без окна 7 дней; кластеры через `dedup.save_draft` — дубль сливается, а не плодит новую статью; заметки вне кластеров сохраняются отдельными «Заметками»); `services/notion.py` — фильтр даты только при `days_limit`
- [x] Связывание сохранённых статей через `linking.link_knowledge_item` (ошибки связывания не роняют запуск)
- [x] Журнал действий: миграция v8 `analyst_runs`, `core/analyst_journal.py` (`record_run`, `list_runs`, `last_run`, `count_runs`; статусы done/empty/error/skipped, счётчики и детали)
- [x] Тесты `tests/test_analyst_v2.py` (12) зелёные; всего 237 OK; `py_compile` OK

### 3.6 Очередь обзора `/review`: сироты, дубли, устаревшее; кнопки «связать / объединить / архивировать» — ЗАВЕРШЁН
- [x] Очередь обзора: `core/review.py` (`find_review_queue`: дубли по `dedup.find_duplicate_pairs`, устаревшее по статусу «Устарело», сироты — активные без связей; категории не пересекаются), `format_review_summary`, `format_issue`, `iter_issues`
- [x] Действия: `link_item` (кандидаты → LLM → связи), `merge_duplicate` / `merge_with_best_duplicate` / `find_merge_pair` (слияние блоков/тегов/источников, перенос связей, архивация дубля), `archive_item` (Notion `archive_page` + статус «Архив»)
- [x] Telegram: команда `/review` (`cmd_review` — сводка + карточки с кнопками «🔗 Связать / 🔀 Объединить / 🗄 Архивировать»), callback `review:<action>:<page_id>` (`handle_review_callback`), команда в меню и `CallbackQueryHandler`
- [x] Тесты `tests/test_review.py` (18) зелёные; всего 255 OK; `py_compile` OK

- [x] 3.1 · [x] 3.2 · [x] 3.3 · [x] 3.4 · [x] 3.5 · [x] 3.6

## Этап 4 — «Помощник» (P3) — ЗАВЕРШЁН

### 4.1 Проекты: сущность, привязка задач и заметок, обзор проектов — ЗАВЕРШЁН
- [x] Сущность проекта: миграция v9 `projects` (name / name_key, описание, статус active/paused/done/archived, created_at / updated_at), `core/projects.py` (`create_project`, `ensure_project`, `get_project`, `list_projects`, `update_project`, `set_status`, нормализация названия и статусов)
- [x] Привязка задач и заметок: `notion.create_task(..., project=...)` пишет свойство «Проект»; `_write_triage_item` передаёт проект и регистрирует его (`projects.ensure_project`); `sync_from_index` авто-регистрирует проекты из `task_index` и `knowledge_items` (кроме архивных знаний); `search_sync` обновляет проекты
- [x] Обзор проектов: `get_overview` / `list_summaries` (активные/выполненные/просроченные задачи, ближайший срок, знания), `format_projects_list`, `format_project_card`; команды `/projects` (список, `/projects add <название>`), `/project <название>`, кнопка «📁 Проекты» в меню
- [x] Тесты `tests/test_projects.py` (20) зелёные; всего 275 OK; `py_compile` OK

### 4.2 Напоминания и повторяющиеся задачи: recurrence, планировщик без бесконечного rollover — ЗАВЕРШЁН
- [x] Напоминания: миграция v10 (`reminders`, `task_recurrences`, `task_rollovers`), `core/reminders.py` (локальное время ↔ UTC, `add_reminder`/`list_reminders`/`cancel_reminder`/`due_reminders`/`mark_sent`, `run_reminders_job` с повтором при ошибке отправки), поля triage `remind_at`/`recurrence` + промпт, создание напоминания при записи из triage
- [x] Повторяющиеся задачи: `core/recurrences.py` (правила daily/weekly/monthly/weekdays/yearly/every:N:days|weeks|months, русские синонимы; `create_recurrence`/`list_recurrences`/`set_enabled`/`delete_recurrence`; `run_recurrence_job` — пропущенные периоды перематываются без лавины, максимум одна задача за запуск, ошибка не сдвигает `next_date`)
- [x] Планировщик без бесконечного rollover: `core/rollover.py` (не более `MAX_ROLLOVERS = 3` переносов и не чаще раза в день), «Дворник» пропускает задачи после лимита; фоновые задачи `scheduled_recurrences_job` (04:10), `scheduled_reminders_job` (каждую минуту); команды `/remind`, `/reminders`
- [x] Тесты `tests/test_reminders.py` (15), `tests/test_recurrences.py` (19), обновлён `tests/test_janitor.py` (6) зелёные; всего 309 OK; `py_compile` OK

### 4.3 Дайджесты: утренний/недельный обзор, `/stats` — ЗАВЕРШЁН
- [x] Дайджесты: `core/digests.py` (`build_morning_digest` — задачи на сегодня/просрочка/ближайшие 3 дня/напоминания на сегодня/новые знания/очередь обзора; `build_weekly_digest` — итоги предыдущих 7 дней, планы, знания, проекты, аналитик), фоновые задачи 08:00 и по понедельникам 08:05, команды `/digest`, `/week`
- [x] `/stats`: `collect_stats` / `format_stats` / `build_stats` (Inbox, задачи по статусам, знания по статусам, связи, сироты/дубли/устаревшее, проекты, напоминания, последний запуск «Аналитика»), команда `/stats` в меню и обработчиках
- [x] Тесты `tests/test_digests.py` (10) зелёные; всего 319 OK; `py_compile` OK

### 4.4 Сущности (люди, компании), граф связей — ЗАВЕРШЁН
- [x] Сущности: миграция v11 (`entities` — name/name_key/kind person|company, `entity_links` — упоминания task/knowledge), `core/entities.py` (`extract_entities` — имена собственные и компании по контексту, `ensure_entity`/`get_entity`/`list_entities`/`delete_entity`, `sync_from_index`, `mentions_for_entity`, `entities_for_target`, `co_mentioned`)
- [x] Граф связей: `build_graph` (узлы: люди, компании, задачи, знания; рёбра: `mentions`, `co_mentioned`, типизированные связи знаний, `source` знание→задача), `format_graph_summary`, `format_entity_card`, `format_entities_list`; `search_sync` обновляет сущности
- [x] Telegram: команды `/entities`, `/entity <имя>`, `/graph` (меню и обработчики)
- [x] Тесты `tests/test_entities.py` (17) зелёные; всего 336 OK; `py_compile` OK

### 4.5 Админ-поверхность: дашборд, `/recent`, `/find`, `/undo` — ЗАВЕРШЁН
- [x] Дашборд: `core/dashboard.py` (`collect_dashboard`, `render_dashboard_html` / `build_dashboard_html` — автономная HTML-страница с экранированием, `build_dashboard_text`), Flask-маршрут `/dashboard` с опциональным `DASHBOARD_TOKEN` (`?token=`), команда `/dashboard`
- [x] `/recent`: `core/recent.py` (`collect_recent` — Inbox/знания/задачи/операции/напоминания, сортировка по времени, `format_recent`), команда `/recent [N]`
- [x] `/find`: `core/finder.py` (`find_all` — гибридный поиск + индекс задач без дублей, `format_find_results`), команда `/find <запрос>`
- [x] `/undo`: без аргументов — последняя активная операция; `/undo list` — последние операции; `/undo N` — N-я активная
- [x] Тесты `tests/test_dashboard.py` (13) зелёные; всего 349 OK; `py_compile` OK

### 4.6 Метрики и CI: доля ответов по базе, сироты, дубли; тесты — ЗАВЕРШЁН
- [x] Метрики: миграция v12 `qa_log`, `core/metrics.py` (`log_qa_answer`, `qa_stats` — total/answered/unknown/answer_rate; `knowledge_health` — сироты/дубли/устаревшее/связи; `collect_metrics`/`format_metrics`/`build_metrics_text`), хук записи каждого ответа QA в `core/qa.py` (ошибка записи метрики не роняет QA)
- [x] Команда `/metrics` и JSON-эндпоинт Flask `/metrics` (с тем же `DASHBOARD_TOKEN`, если задан)
- [x] CI: `scripts/ci_check.py` (компиляция всех .py + полный прогон тестов + отчёт метрик), шаблон workflow `.github/workflows/ci.yml` (Python 3.12, `pip install -r requirements.txt`, `python scripts/ci_check.py`)
- [x] Тесты `tests/test_metrics.py` (10) зелёные; всего 359 OK; `py_compile` OK

- [x] 4.1 · [x] 4.2 · [x] 4.3 · [x] 4.4 · [x] 4.5 · [x] 4.6

---

## Журнал выполнения

| Дата | Шаг | Что сделано | Проверка |
|---|---|---|---|
| 2026-12-29 | — | Проект проанализирован, создан PLAN.md, начат этап 0 | — |
| 2026-12-29 | 0.1 | Каркас Version 2: `main.py`, `config.py`, `prompts.py`, `agents/`, `services/`, `tests/` | `python -m py_compile ...` — OK |
| 2026-12-29 | 0.2 | Fail-closed доступ: `is_allowed` → `False` без `ALLOWED_USER_ID`; `config.validate_config()` при старте; логирование отказов | `test_main.py`, `test_config.py` — OK |
| 2026-12-29 | 0.3 | Единые таймзоны: `config.TIMEZONE` (zoneinfo), `now()/today_str()`, убраны `utcnow()`, русские дни недели в промпте | `test_config.py`, `test_prompts.py` — OK; grep `utcnow` — пусто |
| 2026-12-29 | 0.4 | `asyncio.to_thread` для LLM/Notion/транскрибации; `voice.py` — `tempfile` + Groq в потоке + удаление в `finally` | ревью `main.py`, `voice.py`; `py_compile` — OK |
| 2026-12-29 | 0.5 | Notion-клиент: единый `_request`, `NotionAPIError`, ретраи 429/5xx, пагинация, рекурсивные блоки, текст абзацами без обрезки, `title.contains`, убран `notion-client` | `test_notion.py` (16 тестов) — OK |
| 2026-12-29 | 0.6 | Логирование: `logging` вместо `print`, `LOG_LEVEL`, ошибки с контекстом | grep `print(` — пусто; `py_compile` — OK |
| 2026-12-29 | 0.7 | Ветки `error`/unknown intent; статус-сообщение всегда обновляется; понятные ошибки Notion/LLM; Markdown-фолбэк | ревью `main.py:handle_voice`; `py_compile` — OK |
| 2026-12-29 | 0.8 | `requirements.txt` с версиями (убраны `google-generativeai`, `notion-client`; добавлен `tzdata`), `.env.example`, `.gitignore`, `README.md` | файлы на месте; импорт зависимостей — OK |
| 2026-12-29 | 0.9 | Верификация этапа 0, обновление PLAN.md | `python -m unittest discover -s tests -v` — 30 OK; `py_compile` — OK |
| 2026-12-29 | 1.1 | Inbox в SQLite: `core/storage.py` (миграции, WAL), `core/inbox.py` (`InboxItem`, add/get/list/set_status/count), триггер неизменяемости сырья, `ASSISTANT_DB_PATH` | `tests/test_inbox.py` — 8 OK; всего 38 OK; `py_compile` — OK |
| 2026-12-29 | 1.2 | Текстовый захват: `handle_text` сохраняет свободный текст в Inbox (`text`/`forward`), `handle_voice` пишет полный транскрипт до разбора; ошибки БД обрабатываются | `tests/test_capture.py` — 6 OK; всего 44 OK; `py_compile` — OK |
| 2026-12-29 | 1.3 | Подтверждение и отмена: журнал операций (миграция v2, `core/operations.py`), карточка с кнопками «Открыть»/«Отменить», callback `undo:<op_id>`, `/undo`, архивация созданных задач и возврат статуса | `tests/test_operations.py` (6) + `tests/test_undo.py` (7) — OK; всего 57 OK; `py_compile` — OK |
| 2026-12-29 | 1.4 | Triage-контракт: словарь (`vocabulary.json`, `core/vocabulary.py`), `core/triage.py` (валидация, `pending_triage` — миграция v3), промпт с kind/title/тегами/проектом/ссылками/confidence, уточняющие кнопки и callback, общий конвейер голоса и текста | `tests/test_triage.py` (18) + `tests/test_triage_flow.py` (6) — OK; всего 90 OK; `py_compile` — OK |
| 2026-12-29 | 1.5 | Проверка схемы Notion на старте: `notion.validate_database_schema` / `check_schemas`, предупреждения в лог и уведомление, запуск не падает | `tests/test_schema_check.py` (8) — OK; всего 90 OK; `py_compile` — OK |
| 2026-12-29 | 2.1 | FTS5-индекс и синхронизация: миграция v4 (`search_documents`, `search_fts`, `search_sync_state`), `core/search_index.py` (индекс, BM25-поиск, состояние), `core/search_sync.py` (инкрементально по `last_edited_time`; архивные/исчезнувшие удаляются), Notion-хелперы, запуск в `main.py` (04:45 + после старта) и CLI `python -m core.search_sync` | `tests/test_search_index.py` — 16 OK; всего 106 OK; `py_compile` — OK |
| 2026-12-29 | 2.2 | Гибридный поиск: `core/textnorm.py` (стеммер, ё→е, pymorphy3 опционально), `core/embeddings.py` (локальный хеш-эмбеддер 384d, косинус), миграция v5 (`search_fts_norm`, `search_embeddings`), `search_index` (стемминг-поиск, векторное ранжирование, достройка индекса), `core/hybrid_search.py` (RRF: BM25 + стемы + эмбеддинги, топ-N) | `tests/test_hybrid_search.py` — 22 OK; всего 128 OK; `py_compile` — OK |
| 2026-12-29 | 2.3 | Ответы по базе: `core/qa.py` (гибридный поиск → фрагменты → LLM, источники со ссылками, «не знаю» без выдумок), `llm.answer_with_context`, ветка `search_knowledge` в `main.py` переведена на QA, промпт `query_text` обновлён | `tests/test_qa.py` — 9 OK; всего 137 OK; `py_compile` — OK |
| 2026-12-29 | 2.4 | Поиск по задачам: миграция v6 (`task_index`), `core/task_search.py` (refresh_from_pages, search_tasks: статус/теги/проект/даты/запрос, Done/Archived исключены), `search_sync` обновляет индекс задач, ветка `search_calendar` в `main.py` переведена на фильтры, промпт расширен | `tests/test_task_search.py` — 14 OK; всего 151 OK; `py_compile` — OK |
| 2026-12-29 | 2.5 | Поиск по обеим БД и телу страниц: синхронизация задач и знаний, гибридный поиск по обеим базам без фильтра (и с фильтром `database_id`), поиск по телу страниц, QA-источники из обеих баз | `tests/test_search_both_dbs.py` — 6 OK; всего 157 OK; `py_compile` — OK |
| 2026-12-29 | 3.1 | Схема «Знания»: `core/knowledge.py` (типы, статусы, тезис, тело блоками, теги из словаря, проект, источники, валидация `validate_knowledge`), миграция v7 (`knowledge_items`, `knowledge_relations` — двусторонние типизированные связи), Notion-схема (Тезис/Тип/Статус/Теги/Связи/Проект/Источник, проверка `dual_property`, `create_knowledge_record` с блоками и связями, `get_page_blocks`, `set_page_relations`), синхронизация знаний в `search_sync` | `tests/test_knowledge.py` — 25 OK; `tests/test_schema_check.py` обновлён; всего 182 OK; `py_compile` — OK |
| 2026-12-29 | 3.2 | Словари в конфиге: `vocabulary.json` (+ `relation_types`), `core/vocabulary.py` (`relation_types`, `save_vocabulary`, `add_entry`, `remove_entry`, `format_vocabulary`), типы связей знания проверяются по словарю; админ-команда `/vocab` (показ, add/remove категория/тег/связь, атомарная запись, только владелец) | `tests/test_vocabulary.py` — 15 OK; всего 197 OK; `py_compile` — OK |
| 2026-12-29 | 3.3 | Дедупликация знаний: `core/dedup.py` (`find_duplicates` по эмбеддингам, стемам тезиса, общим источникам и тегам; `merge_draft` — объединение тегов/источников и дописывание новых блоков; `save_draft` — обновление существующего вместо дубля); `knowledge.upsert_item` / `update_item`; `notion.create_knowledge_page` / `update_knowledge_record` | `tests/test_dedup.py` — 13 OK; всего 210 OK; `py_compile` — OK |
| 2026-12-29 | 3.4 | Связывание знаний: `core/linking.py` (кандидаты по эмбеддингам, сущностям, тегам, источникам и тезису; `parse_link_response`; `apply_links` с зеркалом Notion; `link_knowledge_item`), `llm.confirm_knowledge_links`, типы связей из словаря | `tests/test_linking.py` — 15 OK; всего 225 OK; `py_compile` — OK |
| 2026-12-29 | 3.5 | «Аналитик» v2: все необработанные заметки (`days_limit=None`), кластеры через дедупликацию (`dedup.save_draft`), одиночные заметки — отдельными «Заметками», связывание статей (`linking.link_knowledge_item`), журнал действий (миграция v8 `analyst_runs`, `core/analyst_journal.py`), статусы done/empty/error/skipped | `tests/test_analyst_v2.py` — 12 OK; всего 237 OK; `py_compile` — OK |
| 2026-12-29 | 3.6 | Очередь обзора `/review`: `core/review.py` (дубли через `dedup.find_duplicate_pairs`, сироты, устаревшее; `format_review_summary` / `format_issue` / `iter_issues`), действия «связать / объединить / архивировать» (`link_item`, `merge_duplicate`, `merge_with_best_duplicate`, `archive_item` с переносом связей и архивацией дубля), команда `/review` и callback-кнопки в `main.py` | `tests/test_review.py` — 18 OK; всего 255 OK; `py_compile` — OK |
| 2026-12-29 | 4.1 | Проекты: миграция v9 `projects`, `core/projects.py` (сущность, статусы, `ensure_project`/`get_project`/`update_project`/`list_projects`, `sync_from_index` из `task_index` и `knowledge_items`, обзор `get_overview`/`list_summaries` с активными/выполненными/просроченными задачами и знаниями, форматирование), `notion.create_task(..., project=...)` и передача проекта из triage, `search_sync` авторегистрирует проекты, команды `/projects`, `/project`, кнопка «📁 Проекты» | `tests/test_projects.py` — 20 OK; всего 275 OK; `py_compile` — OK |
| 2026-12-29 | 4.2 | Напоминания и повторы: миграция v10 (`reminders`, `task_recurrences`, `task_rollovers`), `core/reminders.py` (время локальное↔UTC, CRUD, `run_reminders_job`), `core/recurrences.py` (правила повторов, `run_recurrence_job` без лавины пропущенных периодов), `core/rollover.py` (лимит 3 переноса и не чаще раза в день), triage-поля `remind_at`/`recurrence` + промпт, фоновые задачи и команды `/remind`, `/reminders` | `tests/test_reminders.py` 15 + `tests/test_recurrences.py` 19 + `tests/test_janitor.py` 6; всего 309 OK; `py_compile` — OK |
| 2026-12-29 | 4.3 | Дайджесты и статистика: `core/digests.py` (`build_morning_digest`, `build_weekly_digest`, `collect_stats`/`format_stats`/`build_stats`), фоновые задачи 08:00 и пн 08:05, команды `/digest`, `/week`, `/stats` | `tests/test_digests.py` — 10 OK; всего 319 OK; `py_compile` — OK |
| 2026-12-29 | 4.4 | Сущности и граф связей: миграция v11 (`entities`, `entity_links`), `core/entities.py` (извлечение людей/компаний, CRUD, `sync_from_index`, упоминания, со-упоминания, `build_graph` + форматирование), `search_sync` обновляет сущности, команды `/entities`, `/entity`, `/graph` | `tests/test_entities.py` — 17 OK; всего 336 OK; `py_compile` — OK |
| 2026-12-29 | 4.5 | Админ-поверхность: `core/dashboard.py` (HTML-дашборд + текст), Flask `/dashboard` с `DASHBOARD_TOKEN`; `core/recent.py` и `core/finder.py`; команды `/dashboard`, `/recent`, `/find`; `/undo` расширен (`list`, номер операции) | `tests/test_dashboard.py` — 13 OK; всего 349 OK; `py_compile` — OK |
| 2026-12-29 | 4.6 | Метрики и CI: миграция v12 (`qa_log`), `core/metrics.py` (доля ответов по базе `qa_stats`, здоровье знаний `knowledge_health` — сироты/дубли/устаревшее, `format_metrics`), хук в `core/qa.py`, команда `/metrics` и JSON `/metrics` (с `DASHBOARD_TOKEN`); `scripts/ci_check.py` (компиляция + тесты + метрики) и шаблон `.github/workflows/ci.yml` | `tests/test_metrics.py` — 10 OK; всего 359 OK; `py_compile` — OK |
| 2026-12-30 | — | Исправлена ошибка «Не удалось разобрать сообщение (ошибка LLM)» после вывода Groq модели `llama-3.3-70b-versatile` (16.08.2026): дефолт `openai/gpt-oss-120b`, авто-замена выведенных моделей `config.resolve_llm_model`, предупреждение в лог, обновлены `.env.example`, `README.md`; исправлен устаревший тест CI workflow (`working-directory: .`) | `tests/test_config.py` + 2 теста; всего 361 OK; `py_compile` — OK; `scripts/ci_check.py` — OK |
| 2026-12-30 | — | Исправлена ошибка записи задачи при отсутствии свойства «Проект» в базе задач Notion: `create_task` при ошибке Notion создаёт задачу без проекта (с предупреждением в лог), «Проект» добавлен в `TASK_REQUIRED_PROPERTIES`, обновлены README и тесты | `tests/test_notion.py` +2, `tests/test_schema_check.py` +1; всего 364 OK; `py_compile` — OK; `scripts/ci_check.py` — OK |
