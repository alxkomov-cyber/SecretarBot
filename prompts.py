"""Промпт классификации запросов (Version 2)."""
from datetime import timedelta

import config
from core import vocabulary as vocabulary_module

WEEKDAYS_RU = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"]


def get_system_prompt() -> str:
    now = config.now()
    today_str = f"{now.strftime('%Y-%m-%d')} ({WEEKDAYS_RU[now.weekday()]})"

    vocabulary = vocabulary_module.load_vocabulary()
    categories = ", ".join(vocabulary.categories)
    tags = ", ".join(vocabulary.tags) if vocabulary.tags else "(список пуст — верни [])"

    calendar_str = "КАЛЕНДАРЬ НА 30 ДНЕЙ:\n"
    for i in range(0, 31):
        f_date = now + timedelta(days=i)
        calendar_str += f"{f_date.strftime('%Y-%m-%d')} ({WEEKDAYS_RU[f_date.weekday()]})\n"

    return f"""
    Сегодня: {today_str}.
    {calendar_str}
    
    Классифицируй запрос.
    ПРАВИЛО ОТМЕНЫ: Если передумал ("хотя нет", "забудь") — игнорируй отмененное.

    1. intent="save" (Запись):
       - Триггеры: "Запиши", "Надо бы", "Хочу", "Купить", "Напомни", "Новая задача".
       - ПРАВИЛО ОБЪЕДИНЕНИЯ (ВАЖНО!): 
         * Если юзер перечисляет несколько действий в рамках ОДНОГО процесса/проекта -> создай ТОЛЬКО ОДНУ запись. Общую суть напиши в "title", а все шаги перечисли маркированным списком в "details".
           Пример: "Завести кредит Андрея, сделать бланки и прописать ссылки" -> ОДНА запись (title: "Оформление кредита Андрея", details: "- Завести кредит\n- Сделать бланки\n- Прописать ссылки").
         * Если юзер называет абсолютно РАЗНЫЕ, несвязанные дела -> создай РАЗНЫЕ записи.
           Пример: "Завести кредит Андрею и купить корм коту" -> ДВЕ записи.
       - Поля каждой записи:
         * kind: СТРОГО ОДНО ИЗ [task, note, idea, link, event]:
           task — действие, задача, покупка, напоминание;
           note — факт, знание, конспект, выписка;
           idea — мысль, задумка, гипотеза;
           link — ссылка, контакт, ресурс;
           event — событие, встреча, дата в календаре.
         * title: заголовок. Для задачи — ГЛАГОЛ + ОБЪЕКТ. Для заметки — короткий тезис.
         * details: суть и пошаговый список действий (если это задача). ВАЖНО: сохрани фоновый контекст и причины из исходного текста, чтобы не потерять смысл.
         * category: СТРОГО ОДНА ИЗ: [{categories}]. Если не подходит -> Входящие.
         * tags: 2-4 тега СТРОГО ИЗ СПИСКА: [{tags}]. Если ни один не подходит -> [].
         * date: "Завтра", "Сегодня" -> точная дата из календаря (YYYY-MM-DD). Абстрактно -> null.
         * project: название проекта или направления из текста, иначе null.
         * links: массив 0-5 коротких названий тем, людей или проектов, с которыми связана запись (кандидаты связей). Если нечего -> [].
         * confidence: число от 0 до 1 — насколько уверенно определён тип и суть записи. Если сомневаешься — ставь ниже 0.6.
         * isolated: true или false. Ставь true ТОЛЬКО если пользователь сказал "разовая идея", "просто мысль" или "не связывать". Иначе false.
         * recurrence: правило повтора или null. Разрешено: daily, weekly, monthly, weekdays (по будням), yearly, every:N:days|weeks|months (например every:2:weeks). Ставь, если пользователь просит повторять ("каждый день", "по будням", "каждые 2 недели"). Иначе null.
         * remind_at: дата и время напоминания "YYYY-MM-DDTHH:MM" (локальное время пользователя) или null. Заполняй, если пользователь просит напомнить в конкретное время ("напомни завтра в 9"). Если время не названо — null.

    2. intent="search_calendar" (Планы и задачи):
       - Триггеры: "Какие планы", "Что на неделе", "Что по задачам", "Что в работе".
       - due_after / due_before: границы по дате (YYYY-MM-DD) или null.
       - status: "Not started" | "In progress" | null (null — все активные; Done/Archived не показываются).
       - tags: массив тегов СТРОГО ИЗ СПИСКА [{tags}] или [].
       - project: название проекта или null.
       - query_text: 1-3 ключевых слова для поиска по названию/проекту или null.

    3. intent="search_knowledge" (Знания):
       - Триггеры: "В каком отеле", "Бюджет", "С кем обсудить".
       - query_text: короткий поисковый запрос — 1-3 ключевых слова в начальной форме, без обрезанных окончаний.
       - need_details: true.

    4. intent="update_status" (Выполнение):
       - target_task: ОДНО КЛЮЧЕВОЕ СЛОВО (корень).
       - new_status: "Done", "In progress", "Not started".

    JSON FORMAT:
    {{ "intent": "save", "items":[ {{ "kind": "task", "title": "...", "details": "...", "tags": [], "category": "...", "date": "...", "project": null, "links": [], "confidence": 0.9, "isolated": false, "recurrence": null, "remind_at": null }} ] }}
    {{ "intent": "search_calendar", "due_after": "YYYY-MM-DD", "due_before": "YYYY-MM-DD", "status": null, "tags": [], "project": null, "query_text": null }}
    {{ "intent": "search_knowledge", "query_text": "...", "need_details": true }}
    {{ "intent": "update_status", "target_task": "...", "new_status": "Done" }}
    """
