"""Доступ к Notion API (Version 2).

Один HTTP-слой на весь модуль:
- проверка HTTP-статусов и внятные исключения (NotionAPIError);
- ретраи на 429/5xx и сетевые ошибки;
- пагинация query-запросов (has_more) и чтения блоков;
- рекурсивное чтение вложенных блоков страницы;
- запись длинного текста несколькими абзацами (лимит Notion — 2000 символов на rich_text);
- отсутствие ID базы/токена -> NotionConfigError с понятной причиной.
"""
from __future__ import annotations

import logging
import time
from datetime import datetime, timedelta, timezone
from typing import Any

import requests

import config

logger = logging.getLogger(__name__)

NOTION_VERSION = "2022-06-28"
BASE_URL = "https://api.notion.com/v1"
REQUEST_TIMEOUT = 30
MAX_RETRIES = 3
MAX_PAGES = 50  # защита от зацикливания: 50 * 100 = до 5000 страниц
TEXT_LIMIT = 2000
BLOCKS_PER_REQUEST = 100
RETRYABLE_STATUSES = {429, 500, 502, 503, 504}
TEXT_BLOCK_TYPES = {
    "paragraph", "heading_1", "heading_2", "heading_3",
    "bulleted_list_item", "numbered_list_item", "quote", "callout", "code", "toggle",
}
NON_RECURSIVE_BLOCKS = {"child_page", "child_database"}
KNOWLEDGE_BLOCK_TYPES = frozenset({
    "paragraph", "heading_1", "heading_2", "heading_3",
    "bulleted_list_item", "numbered_list_item", "quote", "code",
})
DEFAULT_KNOWLEDGE_TYPE = "Статья"
DEFAULT_KNOWLEDGE_STATUS = "Актуально"


class NotionAPIError(RuntimeError):
    """Notion вернул ошибку или недоступен."""

    def __init__(self, method: str, path: str, status_code: int | None, message: str):
        self.method = method
        self.path = path
        self.status_code = status_code
        self.message = message
        suffix = f"HTTP {status_code}" if status_code is not None else "network error"
        super().__init__(f"Notion API {method} {path} ({suffix}): {message}")


class NotionConfigError(RuntimeError):
    """В конфигурации не задан токен или ID базы."""


# --- низкоуровневый HTTP-слой ---

def _extract_error_message(response: requests.Response) -> str:
    try:
        data = response.json()
    except ValueError:
        text = (response.text or "").strip()
        return text[:500] if text else f"HTTP {response.status_code}"
    if isinstance(data, dict):
        return str(data.get("message") or data.get("code") or f"HTTP {response.status_code}")
    return f"HTTP {response.status_code}"


def _retry_delay(response: requests.Response, attempt: int) -> float:
    retry_after = response.headers.get("Retry-After")
    if retry_after:
        try:
            return min(float(retry_after), 30.0)
        except ValueError:
            pass
    return float(2 ** (attempt - 1))  # 1, 2, 4 секунды


def _raw_request(
    method: str,
    url: str,
    *,
    headers: dict,
    json_payload: dict | None,
    params: dict | None,
    timeout: int,
) -> requests.Response:
    """Тонкая обёртка над requests.request (удобно подменять в тестах)."""
    return requests.request(
        method, url, headers=headers, json=json_payload, params=params, timeout=timeout
    )


def _request(method: str, path: str, payload: dict | None = None, params: dict | None = None) -> dict:
    if not config.NOTION_TOKEN:
        raise NotionConfigError("NOTION_TOKEN не задан — нечего отправлять в Notion.")
    url = path if path.startswith("http") else f"{BASE_URL}{path}"
    headers = {
        "Authorization": f"Bearer {config.NOTION_TOKEN}",
        "Notion-Version": NOTION_VERSION,
        "Content-Type": "application/json",
    }
    last_exc: Exception | None = None
    for attempt in range(1, MAX_RETRIES + 1):
        try:
            response = _raw_request(
                method,
                url,
                headers=headers,
                json_payload=payload,
                params=params,
                timeout=REQUEST_TIMEOUT,
            )
        except requests.RequestException as exc:
            last_exc = exc
            if attempt == MAX_RETRIES:
                break
            logger.warning(
                "Notion %s %s: сетевая ошибка (попытка %d/%d): %s",
                method, path, attempt, MAX_RETRIES, exc,
            )
            time.sleep(float(attempt))
            continue

        if response.status_code < 400:
            if not response.content:
                return {}
            try:
                return response.json()
            except ValueError:
                return {}

        message = _extract_error_message(response)
        if response.status_code in RETRYABLE_STATUSES and attempt < MAX_RETRIES:
            delay = _retry_delay(response, attempt)
            logger.warning(
                "Notion %s %s: HTTP %d (попытка %d/%d), повтор через %.1f с: %s",
                method, path, response.status_code, attempt, MAX_RETRIES, delay, message,
            )
            time.sleep(delay)
            continue
        raise NotionAPIError(method, path, response.status_code, message)

    raise NotionAPIError(method, path, None, str(last_exc) if last_exc else "неизвестная ошибка")


# --- чтение ---

def query_database(database_id: str, payload: dict | None = None) -> list[dict]:
    """Возвращает все страницы базы, учитывая пагинацию (has_more / start_cursor)."""
    if not database_id:
        raise NotionConfigError("ID базы Notion не задан.")
    results: list[dict] = []
    cursor: str | None = None
    for _ in range(MAX_PAGES):
        body: dict[str, Any] = dict(payload or {})
        body.setdefault("page_size", 100)
        if cursor:
            body["start_cursor"] = cursor
        data = _request("POST", f"/databases/{database_id}/query", payload=body)
        results.extend(data.get("results", []))
        if not data.get("has_more"):
            return results
        cursor = data.get("next_cursor")
        if not cursor:
            return results
    logger.warning(
        "Notion: достигнут лимит %d страниц — результаты могут быть неполными (database_id=%s)",
        MAX_PAGES, database_id,
    )
    return results


def _list_block_children(block_id: str) -> list[dict]:
    """Все дочерние блоки одного уровня с пагинацией."""
    results: list[dict] = []
    cursor: str | None = None
    while True:
        params: dict[str, Any] = {"page_size": 100}
        if cursor:
            params["start_cursor"] = cursor
        data = _request("GET", f"/blocks/{block_id}/children", params=params)
        results.extend(data.get("results", []))
        if not data.get("has_more"):
            return results
        cursor = data.get("next_cursor")
        if not cursor:
            return results


def _collect_text(block_id: str, parts: list[str], depth: int, max_depth: int) -> None:
    for block in _list_block_children(block_id):
        block_type = block.get("type")
        payload = block.get(block_type) if block_type else None
        if isinstance(payload, dict) and block_type in TEXT_BLOCK_TYPES:
            rich_text = payload.get("rich_text") or []
            text = "".join(t.get("plain_text", "") for t in rich_text).strip()
            if text:
                parts.append(text)
        if (
            block.get("has_children")
            and block_type not in NON_RECURSIVE_BLOCKS
            and depth < max_depth
        ):
            _collect_text(block["id"], parts, depth + 1, max_depth)


def get_page_content(page_id: str, *, max_depth: int = 5) -> str:
    """Текст страницы целиком: вложенные блоки, списки, заголовки и т.д."""
    parts: list[str] = []
    _collect_text(page_id, parts, 0, max_depth)
    return "\n".join(parts)


def get_page_blocks(page_id: str, *, max_depth: int = 5) -> list[dict]:
    """Блоки страницы документом: [{"type": ..., "text": ...}] (рекурсивно, с пагинацией)."""
    blocks: list[dict] = []

    def walk(block_id: str, depth: int) -> None:
        for block in _list_block_children(block_id):
            block_type = block.get("type")
            payload = block.get(block_type) if block_type else None
            if isinstance(payload, dict) and block_type in TEXT_BLOCK_TYPES:
                text = "".join(
                    t.get("plain_text", "") for t in payload.get("rich_text") or []
                ).strip()
                if text:
                    blocks.append({"type": block_type, "text": text})
            if (
                block.get("has_children")
                and block_type not in NON_RECURSIVE_BLOCKS
                and depth < max_depth
            ):
                walk(block["id"], depth + 1)

    walk(page_id, 0)
    return blocks


# --- служебные ---

def _safe_get(data: dict, path_list: list[str]):
    current: Any = data
    for key in path_list:
        if isinstance(current, dict):
            current = current.get(key)
        else:
            return None
        if current is None:
            return None
    return current


def _get_title(page: dict) -> str:
    """Заголовок страницы: первое title-свойство (независимо от имени)."""
    for prop in (page.get("properties") or {}).values():
        if isinstance(prop, dict) and prop.get("type") == "title":
            title_list = prop.get("title") or []
            text = "".join(t.get("plain_text", "") for t in title_list).strip()
            if text:
                return text
    return "Без названия"


def extract_page_title(page: dict) -> str:
    """Публичный доступ к заголовку страницы (для поискового индекса)."""
    return _get_title(page)


def extract_properties_text(page: dict) -> str:
    """Текст свойств страницы (без title): select/status/multi_select/rich_text/date/url/number."""
    parts: list[str] = []
    for prop in (page.get("properties") or {}).values():
        if not isinstance(prop, dict):
            continue
        ptype = prop.get("type")
        if ptype == "title":
            continue
        if ptype in ("select", "status"):
            option = prop.get(ptype)
            if isinstance(option, dict) and option.get("name"):
                parts.append(str(option["name"]))
        elif ptype == "multi_select":
            for option in prop.get("multi_select") or []:
                if isinstance(option, dict) and option.get("name"):
                    parts.append(str(option["name"]))
        elif ptype == "rich_text":
            text = "".join(t.get("plain_text", "") for t in prop.get("rich_text") or []).strip()
            if text:
                parts.append(text)
        elif ptype == "date":
            date_obj = prop.get("date")
            if isinstance(date_obj, dict) and date_obj.get("start"):
                parts.append(str(date_obj["start"]))
        elif ptype == "url" and prop.get("url"):
            parts.append(str(prop["url"]))
        elif ptype == "number" and prop.get("number") is not None:
            parts.append(str(prop["number"]))
    return " ".join(parts).strip()


def _split_text(text: str, limit: int = TEXT_LIMIT) -> list[str]:
    """Разбивает текст на чанки построчно; слишком длинная строка режется по символам."""
    chunks: list[str] = []
    for line in text.split("\n"):
        if len(line) <= limit:
            chunks.append(line)
            continue
        for start in range(0, len(line), limit):
            chunks.append(line[start:start + limit])
    return chunks


def text_to_paragraph_blocks(text: str) -> list[dict]:
    """Текст -> блоки-абзацы (Notion: не более TEXT_LIMIT символов в одном rich_text)."""
    blocks: list[dict] = []
    for chunk in _split_text(text):
        if chunk:
            blocks.append({
                "object": "block",
                "type": "paragraph",
                "paragraph": {"rich_text": [{"type": "text", "text": {"content": chunk}}]},
            })
        else:
            blocks.append({
                "object": "block",
                "type": "paragraph",
                "paragraph": {"rich_text": []},
            })
    return blocks


# --- запись ---

def _append_blocks(page_id: str, blocks: list[dict]) -> None:
    for start in range(0, len(blocks), BLOCKS_PER_REQUEST):
        batch = blocks[start:start + BLOCKS_PER_REQUEST]
        _request("PATCH", f"/blocks/{page_id}/children", payload={"children": batch})


def _create_page(database_id: str, properties: dict, blocks: list[dict]) -> dict:
    first_batch = blocks[:BLOCKS_PER_REQUEST]
    payload: dict[str, Any] = {"parent": {"database_id": database_id}, "properties": properties}
    if first_batch:
        payload["children"] = first_batch
    page = _request("POST", "/pages", payload=payload)
    remaining = blocks[BLOCKS_PER_REQUEST:]
    if remaining:
        _append_blocks(page["id"], remaining)
    return page


def _is_missing_property_error(exc: NotionAPIError, property_name: str) -> bool:
    """True, если Notion отверг свойство, которого нет в схеме базы."""
    message = (exc.message or "").lower()
    return (
        exc.status_code == 400
        and property_name.lower() in message
        and ("not a property" in message or "does not exist" in message)
    )


def create_task(
    title,
    category="Входящие",
    due_date=None,
    content_text=None,
    tags=None,
    is_isolated=False,
    project=None,
) -> dict:
    if not config.NOTION_DB_ID:
        raise NotionConfigError("NOTION_DATABASE_ID не задан")
    if not category:
        category = "Входящие"
    if not title:
        title = (content_text[:40] + "...") if content_text else "Новая заметка"

    properties: dict[str, Any] = {
        "Задача": {"title": [{"text": {"content": title[:TEXT_LIMIT]}}]},
        "Категория": {"select": {"name": category}},
        "Теги": {"multi_select": [{"name": t} for t in (tags or [])]},
        "Изолированно": {"checkbox": bool(is_isolated)},
    }
    if due_date:
        properties["Дата"] = {"date": {"start": due_date}}
    project_name = str(project).strip() if project else ""
    if project_name:
        properties["Проект"] = {"select": {"name": project_name}}

    blocks = text_to_paragraph_blocks(content_text or "...")
    try:
        page = _create_page(config.NOTION_DB_ID, properties, blocks)
    except NotionAPIError as exc:
        if not (project_name and _is_missing_property_error(exc, "Проект")):
            raise
        logger.warning(
            "Notion: в базе задач нет свойства «Проект» — создаю задачу «%s» без проекта",
            title,
        )
        fallback_properties = {
            key: value for key, value in properties.items() if key != "Проект"
        }
        page = _create_page(config.NOTION_DB_ID, fallback_properties, blocks)
    logger.info("Notion: создана задача page_id=%s", page.get("id"))
    return page


def search_advanced(text_query=None, due_after=None, due_before=None, return_raw=False):
    if not config.NOTION_DB_ID:
        raise NotionConfigError("NOTION_DATABASE_ID не задан")
    and_filters: list[dict] = []
    if text_query:
        # ВАЖНО: свойство «Задача» — title; Notion ждёт фильтр title.contains, а не rich_text.
        and_filters.append({"property": "Задача", "title": {"contains": text_query}})
    if due_after:
        and_filters.append({"property": "Дата", "date": {"on_or_after": due_after}})
    if due_before:
        and_filters.append({"property": "Дата", "date": {"on_or_before": due_before}})
    payload = {"filter": {"and": and_filters}} if and_filters else {}

    pages = query_database(config.NOTION_DB_ID, payload)
    if return_raw:
        return pages
    results = []
    for page in pages:
        props = page.get("properties") or {}
        results.append({
            "id": page.get("id"),
            "title": _get_title(page),
            "status": _safe_get(props, ["Статус", "status", "name"]) or "Unknown",
            "date": _safe_get(props, ["Дата", "date", "start"]),
            "url": page.get("url"),
        })
    return results


_STATUS_MAP = {
    "Done": "Done",
    "Completed": "Done",
    "In progress": "In progress",
    "Not started": "Not started",
}


def _patch_status(page_id: str, status_name: str) -> None:
    _request(
        "PATCH",
        f"/pages/{page_id}",
        payload={"properties": {"Статус": {"status": {"name": status_name}}}},
    )
    logger.info("Notion: статус страницы %s -> %s", page_id, status_name)


def change_task_status(task_query: str, new_status_key: str = "Done") -> dict | None:
    """Меняет статус задачи, найденной по тексту. Возвращает данные для отмены или None."""
    found = search_advanced(text_query=task_query)
    if not found:
        return None
    page = found[0]
    final_status = _STATUS_MAP.get(new_status_key, "Done")
    previous_status = page.get("status")
    _patch_status(page["id"], final_status)
    return {
        "page_id": page["id"],
        "title": page["title"],
        "url": page.get("url"),
        "previous_status": previous_status,
        "new_status": final_status,
    }


def archive_page(page_id: str) -> bool:
    """Архивирует страницу Notion (убирает из рабочего пространства)."""
    _request("PATCH", f"/pages/{page_id}", payload={"archived": True})
    logger.info("Notion: страница %s архивирована", page_id)
    return True


def update_status(task_name_query_or_id, new_status_key="Done", exact_status=False):
    if exact_status:
        _patch_status(task_name_query_or_id, new_status_key)
        return True
    changed = change_task_status(task_name_query_or_id, new_status_key)
    if changed is None:
        return f"🤷‍♂️ Не нашел задачу '{task_name_query_or_id}'."
    return f"✅ Задача '**{changed['title']}**' -> {changed['new_status']}."


def get_overdue_tasks(today_date_str: str) -> list[dict]:
    payload = {"filter": {"and": [
        {"property": "Дата", "date": {"before": today_date_str}},
        {"property": "Статус", "status": {"does_not_equal": "Done"}},
        {"property": "Статус", "status": {"does_not_equal": "Archived"}},
    ]}}
    pages = query_database(config.NOTION_DB_ID, payload)
    results = []
    for page in pages:
        tags_data = _safe_get(page.get("properties") or {}, ["Теги", "multi_select"]) or []
        results.append({
            "id": page["id"],
            "tags": [t["name"] for t in tags_data if t.get("name")],
        })
    return results


def update_task_overdue(page_id: str, new_date: str, tags_list: list[str]) -> bool:
    _request(
        "PATCH",
        f"/pages/{page_id}",
        payload={"properties": {
            "Дата": {"date": {"start": new_date}},
            "Теги": {"multi_select": [{"name": t} for t in tags_list]},
        }},
    )
    return True


def get_tasks_to_archive(cutoff_date_iso: str) -> list[dict]:
    payload = {"filter": {"and": [
        {"property": "Статус", "status": {"equals": "Done"}},
        {"property": "Изменено", "last_edited_time": {"before": cutoff_date_iso}},
    ]}}
    return [{"id": page["id"]} for page in query_database(config.NOTION_DB_ID, payload)]


def get_unprocessed_ideas(days_limit: int | None = None) -> list[dict]:
    """Необработанные заметки. days_limit=None — все (без окна по дате создания)."""
    filters: list[dict] = [
        {"property": "Категория", "select": {"does_not_equal": "Покупки"}},
        {"property": "Обработано ИИ", "checkbox": {"equals": False}},
        {"property": "Изолированно", "checkbox": {"equals": False}},
    ]
    if days_limit is not None:
        cutoff_date = (
            (datetime.now(timezone.utc) - timedelta(days=days_limit))
            .isoformat()
            .replace("+00:00", "Z")
        )
        filters.append(
            {"property": "Дата создания", "created_time": {"on_or_after": cutoff_date}}
        )
    payload = {"filter": {"and": filters}}
    pages = query_database(config.NOTION_DB_ID, payload)
    return [{"id": p["id"], "title": _get_title(p)} for p in pages]


def get_orphan_ideas() -> list[dict]:
    payload = {"filter": {"and": [
        {"property": "Категория", "select": {"does_not_equal": "Покупки"}},
        {"property": "Дата", "date": {"is_empty": True}},
        {"property": "Обработано ИИ", "checkbox": {"equals": False}},
        {"property": "Изолированно", "checkbox": {"equals": False}},
    ]}}
    pages = query_database(config.NOTION_DB_ID, payload)
    return [
        {"id": page.get("id"), "title": _get_title(page), "url": page.get("url")}
        for page in pages
    ]


def mark_as_processed(page_id: str) -> None:
    _request("PATCH", f"/pages/{page_id}", payload={"properties": {"Обработано ИИ": {"checkbox": True}}})


def knowledge_blocks_to_notion(blocks) -> list[dict]:
    """Блоки знания [{type, text}] -> блоки Notion API (длинный текст делится по лимиту)."""
    result: list[dict] = []
    for raw in blocks or []:
        if not isinstance(raw, dict):
            continue
        block_type = raw.get("type") or "paragraph"
        text = raw.get("text")
        text = str(text) if text is not None else ""
        if block_type not in KNOWLEDGE_BLOCK_TYPES:
            block_type = "paragraph"
        if block_type == "code":
            for chunk in _split_text(text) or [""]:
                result.append({
                    "object": "block",
                    "type": "code",
                    "code": {
                        "rich_text": [{"type": "text", "text": {"content": chunk}}],
                        "language": "plain text",
                    },
                })
            continue
        if not text.strip() and block_type != "paragraph":
            continue
        chunks = _split_text(text) if text else [""]
        for chunk in chunks:
            if block_type == "paragraph" and not chunk:
                result.append({
                    "object": "block",
                    "type": "paragraph",
                    "paragraph": {"rich_text": []},
                })
                continue
            result.append({
                "object": "block",
                "type": block_type,
                block_type: {
                    "rich_text": [{"type": "text", "text": {"content": chunk}}]
                },
            })
    return result


def create_knowledge_page(
    title,
    content=None,
    *,
    kind=None,
    status=None,
    tags=None,
    source_ids=None,
    project=None,
    blocks=None,
    relation_ids=None,
) -> dict:
    """Создаёт страницу знания в базе знаний и возвращает ответ Notion (id, url, properties)."""
    if not config.KNOWLEDGE_DB_ID:
        raise NotionConfigError("KNOWLEDGE_DB_ID не задан — статьи не будут сохранены")
    title = (title or "").strip() or "Без названия"
    properties: dict[str, Any] = {
        "Тезис": {"title": [{"text": {"content": title[:TEXT_LIMIT]}}]},
        "Тип": {"select": {"name": kind or DEFAULT_KNOWLEDGE_TYPE}},
        "Статус": {"select": {"name": status or DEFAULT_KNOWLEDGE_STATUS}},
        "Теги": {"multi_select": [{"name": t} for t in (tags or [])]},
        "Связи": {"relation": [{"id": rid} for rid in (relation_ids or [])]},
        "Источник": {"relation": [{"id": sid} for sid in (source_ids or [])]},
    }
    if project:
        properties["Проект"] = {"select": {"name": str(project)}}
    if blocks:
        notion_blocks = knowledge_blocks_to_notion(blocks)
    else:
        notion_blocks = text_to_paragraph_blocks(content or "")
    page = _create_page(config.KNOWLEDGE_DB_ID, properties, notion_blocks)
    logger.info("Notion: создана статья знаний page_id=%s", page.get("id"))
    return page


def create_knowledge_record(
    title,
    content=None,
    tags=None,
    source_ids=None,
    *,
    kind=None,
    status=None,
    project=None,
    blocks=None,
    relation_ids=None,
) -> str | None:
    """Создаёт знание по схеме 3.1 и возвращает URL страницы (совместимость с Аналитиком)."""
    page = create_knowledge_page(
        title,
        content,
        kind=kind,
        status=status,
        tags=tags,
        source_ids=source_ids,
        project=project,
        blocks=blocks,
        relation_ids=relation_ids,
    )
    return page.get("url")


def update_knowledge_record(
    page_id: str,
    *,
    title: str | None = None,
    kind: str | None = None,
    status: str | None = None,
    tags=None,
    project=None,
    source_ids=None,
    relation_ids=None,
    append_blocks=None,
) -> dict:
    """Обновляет свойства знания и/или дописывает блоки в конец страницы (3.3)."""
    properties: dict[str, Any] = {}
    if title is not None:
        properties["Тезис"] = {
            "title": [{"text": {"content": ((title or "").strip() or "Без названия")[:TEXT_LIMIT]}}]
        }
    if kind is not None:
        properties["Тип"] = {"select": {"name": kind}}
    if status is not None:
        properties["Статус"] = {"select": {"name": status}}
    if tags is not None:
        properties["Теги"] = {"multi_select": [{"name": t} for t in tags]}
    if project is not None:
        clean_project = str(project).strip()
        properties["Проект"] = (
            {"select": {"name": clean_project}} if clean_project else {"select": None}
        )
    if source_ids is not None:
        properties["Источник"] = {"relation": [{"id": sid} for sid in source_ids]}
    if relation_ids is not None:
        properties["Связи"] = {"relation": [{"id": rid} for rid in relation_ids]}

    page: dict = {}
    if properties:
        page = _request("PATCH", f"/pages/{page_id}", payload={"properties": properties})
    if append_blocks:
        _append_blocks(page_id, knowledge_blocks_to_notion(append_blocks))
    logger.info("Notion: знание %s обновлено", page_id)
    result = dict(page) if isinstance(page, dict) else {}
    result.setdefault("id", page_id)
    return result


def set_page_relations(page_id: str, related_ids: list[str]) -> bool:
    """Обновляет свойство «Связи» (двусторонняя связь) на странице знания."""
    _request(
        "PATCH",
        f"/pages/{page_id}",
        payload={
            "properties": {
                "Связи": {"relation": [{"id": rid} for rid in (related_ids or [])]}
            }
        },
    )
    logger.info("Notion: связи страницы %s обновлены (%d)", page_id, len(related_ids or []))
    return True


# --- ПРОВЕРКА СХЕМЫ (1.5) ---

TASK_REQUIRED_PROPERTIES = {
    "Задача": "title",
    "Категория": "select",
    "Теги": "multi_select",
    "Дата": "date",
    "Статус": "status",
    "Изолированно": "checkbox",
    "Обработано ИИ": "checkbox",
    "Изменено": "last_edited_time",
    "Дата создания": "created_time",
    "Проект": "select",
}

KNOWLEDGE_REQUIRED_PROPERTIES = {
    "Тезис": "title",
    "Тип": "select",
    "Статус": "select",
    "Теги": "multi_select",
    "Связи": "relation",
    "Проект": "select",
    "Источник": "relation",
}
KNOWLEDGE_DUAL_RELATION_PROPERTIES = ("Связи",)


def retrieve_database(database_id: str) -> dict:
    """Метаданные базы (схема свойств)."""
    return _request("GET", f"/databases/{database_id}")


def validate_database_schema(
    database_id: str,
    required: dict[str, str],
    *,
    dual_relations: tuple[str, ...] = (),
) -> list[str]:
    """Проверяет наличие свойств и их типы. Возвращает список проблем (пусто — всё ок)."""
    if not database_id:
        return ["ID базы не задан"]
    data = retrieve_database(database_id)
    properties = data.get("properties") or {}
    problems: list[str] = []
    for name, expected_type in required.items():
        prop = properties.get(name)
        if prop is None:
            problems.append(f"нет свойства «{name}» (ожидается тип {expected_type})")
            continue
        if prop.get("type") != expected_type:
            problems.append(
                f"свойство «{name}» имеет тип {prop.get('type')}, ожидается {expected_type}"
            )
            continue
        if expected_type == "relation" and name in dual_relations:
            relation = prop.get("relation") or {}
            relation_kind = relation.get("type") if isinstance(relation, dict) else None
            if relation_kind and relation_kind != "dual_property":
                problems.append(
                    f"свойство «{name}» — односторонняя связь, нужна двусторонняя (dual_property)"
                )
    return problems


def check_schemas() -> list[str]:
    """Проверяет схему базы задач и (если задана) базы знаний. Не бросает исключения."""
    problems: list[str] = []
    if not config.NOTION_DB_ID:
        problems.append("База задач: NOTION_DATABASE_ID не задан")
    else:
        try:
            for problem in validate_database_schema(config.NOTION_DB_ID, TASK_REQUIRED_PROPERTIES):
                problems.append(f"База задач: {problem}")
        except (NotionAPIError, NotionConfigError) as exc:
            problems.append(f"База задач: не удалось проверить схему — {exc}")
    if config.KNOWLEDGE_DB_ID:
        try:
            for problem in validate_database_schema(
                config.KNOWLEDGE_DB_ID,
                KNOWLEDGE_REQUIRED_PROPERTIES,
                dual_relations=KNOWLEDGE_DUAL_RELATION_PROPERTIES,
            ):
                problems.append(f"База знаний: {problem}")
        except (NotionAPIError, NotionConfigError) as exc:
            problems.append(f"База знаний: не удалось проверить схему — {exc}")
    return problems
